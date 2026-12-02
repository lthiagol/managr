"""The modal overlay.

This is the whole point of the plugin, so it is worth being precise about how
it works.

The overlay runs inside a Herdr popup, which is a real terminal. It puts stdin
into raw mode and reads keystrokes itself. Because the popup is session-modal,
**every** keystroke goes to the overlay and none of them reach Herdr's prefix
handler. That is what gives the overlay its own keyspace: `p` and `v` inside it
are the plugin's, and they cannot shadow a Herdr binding.

Actions are not performed by faking keypresses -- `pane.send_keys` writes into
a pane's PTY and Herdr's key handling sits upstream of that. They are performed
by calling the socket API directly, which is why an action can be a real
operation rather than a "press this yourself" note.

Three states: browsing a layer, typing a value (for renames), and typing a
filter. Escape goes up a level, and closes from the root. Backspace also goes
up a level -- except while a filter is being typed, where it deletes a
character.

A fourth state is the *navigatr*: the spaces, tabs and panes of the running
session, drawn as a tree with a cursor on it. It is not a layer -- a layer
maps keys to actions, and the navigatr is a list of places to go -- so it
has its own keys, its own footer and its own way of scrolling. It lives
inside this overlay rather than in another plugin's popup because a popup is
a singleton in Herdr: only one can be open, and ours already is.

The navigatr comes in two kinds, and the state says which one is open: the
tree of places, and a flat list of every agent in the session with the ones
that want attention first. The same keys, the same footer and the same
filter serve both, and the rows are composed by two different composers:
a tree and a flat list are not the same shape.

A long layer does not fit on the screen, so the rows scroll: the arrows, the
page keys and ctrl+d / ctrl+u move the window. `j` and `k` are *not* scroll
keys -- they are actions in the panes and navigation layers, and taking them
would make those actions unreachable.
"""

import codecs
import os
import re
import signal
import sys
import unicodedata

try:
    import select
except ImportError:  # pragma: no cover - windows
    # mypy types a module name as the module; None marks it missing here.
    select = None  # type: ignore[assignment]

try:
    import termios
    import tty
except ImportError:  # pragma: no cover - windows
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

from . import actions as actions_mod
from . import custom as custom_mod
from . import flags as flags_mod
from . import navigatr as navigatr_mod
from . import table, tuipopup
from . import tree as tree_mod
from . import visuals as visuals_mod
from .client import failure, safe_call
from .keymap import user_config_path as keymap_path
from .table import truncate

# The escape sequences, as bytes: what a read from the terminal returns.
ESC_BYTES = b"\x1b"
CSI_BYTES = b"\x1b["

# Bytes that are a key of their own rather than text. A UTF-8 multi-byte
# character never starts with one of these, so they can be recognised before
# the character decoder sees them.
CONTROL_KEYS = {
    b"\x03": "ctrl-c",
    b"\x04": "ctrl-d",
    b"\x0d": "enter",
    b"\x0a": "enter",
    b"\x7f": "backspace",
    b"\x08": "backspace",
    b"\t": "tab",
}

# The final byte of a CSI sequence, and the key it stands for.
#
# ECMA-48 lets any byte in 0x40-0x7E end a CSI sequence, but a terminal only
# sends the ones below. Accepting any of them would swallow the character
# typed right after an Escape: ESC "[" "x" would be read as one unknown
# sequence, and the "x" would be lost.
CSI_FINALS = {
    b"A": "up",
    b"B": "down",
    b"C": "right",
    b"D": "left",
    b"H": "home",
    b"F": "end",
    b"Z": "backtab",
}

# The "~" family names its key with the parameter in front of it: ESC[3~ is
# Delete, ESC[5~ is PageUp.
CSI_TILDE = {
    "1": "home",
    "2": "insert",
    "3": "delete",
    "4": "end",
    "5": "pageup",
    "6": "pagedown",
    "7": "home",
    "8": "end",
}

# Raw mode turns off output post-processing (termios's cfmakeraw clears
# OPOST), which means ONLCR is off and a bare "\n" moves down a line *without*
# returning the cursor to column 0. Every line would start where the previous
# one ended, and the overlay would render as a diagonal staircase.
#
# The fix is to end every line with "\r\n" explicitly rather than relying on
# the terminal to translate it. Doing it here, rather than switching to
# tty.setcbreak, keeps the guarantee even if Herdr's popup pty happens to
# have OPOST off to begin with.
NL = "\r\n"

# The frame's box-drawing characters. Light, so the frame reads as a frame
# and not as content.
FRAME_TOP_LEFT = "╭"
FRAME_TOP_RIGHT = "╮"
FRAME_BOTTOM_LEFT = "╰"
FRAME_BOTTOM_RIGHT = "╯"
FRAME_HORIZONTAL = "─"
FRAME_VERTICAL = "│"

# The narrowest overlay that is worth framing. Below this the frame costs
# more columns than it says, and the plain layout is kinder.
MIN_FRAME_WIDTH = 12

# The rows the frame costs, besides the item rows.
#
# The render writes, in order: the top border (with the breadcrumb in it),
# the chrome lines, the item rows, and the bottom border -- or the plain
# footer when there is no frame.
#
# The cursor's own row is counted too, and that is the row the frame used
# to forget. Every line the overlay writes ends with a newline, so the last
# newline leaves the cursor on the row *after* the last line: a frame that
# filled the screen exactly scrolled by one row, and the top border -- the
# breadcrumb -- went off the top of the screen.
FRAME_ROWS = 3
PLAIN_ROWS = 2

# The columns of an item row: the overlay's own key, the layer's glyph, the
# description, the Herdr chord, and the note that says a chord has to be
# pressed in Herdr.
#
# The widths are measured from the rows being rendered, so the columns line
# up whatever the labels happen to be.
#
# The note goes before the chord does. A note says "press this in herdr",
# so it means nothing without the chord to press: dropping the chord and
# keeping the note leaves the user with an instruction and no key. The
# order of the columns is the order they are drawn in; the priority is the
# order they are given up in. The glyph goes last of all: it is decoration,
# and a key is worth more than an icon.
ITEM_COLUMNS = [
    table.Column(name="key", min_width=1),
    table.Column(name="icon", optional=True, priority=3, min_width=1),
    table.Column(name="desc", min_width=4),
    table.Column(name="chord", optional=True, priority=1, min_width=1),
    table.Column(name="note", optional=True, priority=0, min_width=1),
]

# Every row starts here, so the rows are set in from the edge.
ROW_INDENT = "  "

# The root's sections, in the order they are drawn. A section with nothing
# in it is not drawn.
ROOT_LAYERS = "layers"
ROOT_GO_TO = "go to"
ROOT_TOOLS = "tools"

# What the tools heading says when every split is its key, shifted: then the
# cells need not say their splits, and the heading says it once for all.
SPLIT_NOTE = "shift = in a split"

# Between two tool cells on one line. Wider than the column gap, so the cells
# read as cells and not as one run of words.
CELL_GAP = 4

# A layer's hint is a list of phrases, split at a comma (with an optional
# "and" after it) or at a bare " and ". A hint is shortened by whole phrases.
HINT_PHRASE = re.compile(r",\s*(?:and\s+)?|\s+and\s+")

# The navigatr: the spaces, tabs and panes of the running session.
#
# It is not a layer. A layer maps keys to actions; the navigatr is a list
# of destinations with a cursor on it, and the key that opens it is the
# overlay's own.
#
# The detail region: the two lines under a navigatr's list, above the
# keys. Herdr's own navigation surface has the same -- the path of the
# selection and its directory -- and the row cannot carry them: the path
# is cut to fit and the directory is not in the row at all.
DETAIL_ROWS = 2

# The width of the status word column in the agents list. The vocabulary
# is fixed -- blocked, working, done, idle, unknown -- so the width is
# too, and "unknown" is the longest of them.
STATUS_WORD_WIDTH = 7

# The panel has to be tall enough for the chrome, the detail and a few
# rows of list, or the detail is not worth the list it would cost.
MIN_DETAIL_HEIGHT = 12

# The fold keys of the places tree, by what they do.
FOLD_KEYS = {" ": "toggle", "x": "all", "h": "left", "l": "right"}

# How many columns of a tree row's name are kept before its state is given
# up: a long title loses its tail first, and the state is what the row is
# for. Short of this, the state goes, and the name is cut last.
TREE_LABEL_FLOOR = 16

# How long the overlay waits for a key before it checks that the session is
# still where it was opened (`_check_while_idle`). One socket round trip a
# second while idle; a click elsewhere closes the overlay within it.
IDLE_CHECK_SECONDS = 1.0

# The agents navigatr: a flat list of every agent in the session, the ones
# that want attention first.
#
# It is a second way of browsing the same session, not a second layer: the
# same keys, the same footer, the same filter, and the cursor on a list
# rather than on a tree.
AGENTS_TITLE = "agents"
AGENTS_HINT = "every agent in this session, the urgent ones first"

# The tree's own glyphs, when the user has not replaced them.
#
# These are box-drawing characters, not Nerd Font icons: they are the
# structure of the tree, and the structure is not decoration. The layer and
# group icons are the font's, and `icons = false` still turns those off.
DEFAULT_BRANCH = "▾"

# The marker of a space that is folded: its rows are hidden, so the space
# says so rather than looking open.
DEFAULT_COLLAPSED = "▸"

# The key that opens the filter.
#
# The layers bind letters and "?" (the reference key), so "/" is free. A
# layer that binds "/" itself keeps it: the filter only takes the key when
# the layer does not want it.
FILTER_KEY = "/"

# Whether the terminal's cursor is shown.
#
# The overlay hides it while it draws a list: every line it writes ends
# with a newline, so the cursor would sit on the row after the frame,
# outside the panel, blinking as a block under the window. The input
# state shows it again, because the user is typing into a line and the
# cursor says where they are.
HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"

# ctrl+u is not one of the control keys the decoder knows, so it arrives as
# a control character inside a "char" key. The decoding is left alone and
# the key is recognised here, next to the other scroll keys.
CTRL_U = "\x15"

# The scroll keys, and how far each one moves: the sign of the move, and
# whether it is a page or a row. Both the layers and the navigatrs read
# this table, and the mover they hand it to is what differs between them.
#
# `j` and `k` are not among them: they are actions in the panes and the
# navigation layers, and taking them would make those actions unreachable.
SCROLL_KEYS = {
    "up": (-1, False),
    "down": (1, False),
    "pageup": (-1, True),
    "pagedown": (1, True),
    "ctrl-d": (1, True),
    "ctrl-u": (-1, True),
}


class Key:
    """A decoded keystroke."""

    def __init__(self, name, char=""):
        self.name = name        # "char", "esc", "enter", "backspace", "up", ...
        self.char = char


def decode(data):
    """Turn the bytes of one complete key into a Key.

    `KeyReader` is what the overlay actually uses: a read from the terminal
    can hold several keys, or half of one, and this function cannot tell the
    difference. It stays for callers that already hold a whole key.
    """
    if not data:
        return Key("eof")
    name = CONTROL_KEYS.get(data)
    if name is not None:
        return Key(name)
    if data == b"\x1b":
        return Key("esc")
    if data.startswith(CSI_BYTES):
        return decode_sequence(data)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return Key("unknown")
    if len(text) == 1:
        return Key("char", text)
    return Key("unknown")


def decode_sequence(sequence):
    """Decode a complete escape sequence, e.g. b"\\x1b[A"."""
    tail = sequence[2:]
    if not tail:
        return Key("unknown")
    final = tail[-1:]
    name = CSI_FINALS.get(final)
    if name is not None:
        return Key(name)
    if final == b"~":
        # ESC[3~ is Delete: the "~" family names the key with the parameter
        # in front of it.
        return Key(CSI_TILDE.get(tail[:-1].decode("ascii", "replace"), "unknown"))
    return Key("unknown")


def csi_final(data):
    """The index of the byte that ends a CSI sequence, or None.

    The final byte has to be one a terminal actually sends. ECMA-48 allows
    any byte in 0x40-0x7E, but accepting any of them would swallow the
    character typed right after an Escape: ESC "[" "x" would be read as one
    unknown sequence, and the "x" would be lost.
    """
    for index in range(2, len(data)):
        byte = data[index : index + 1]
        if not 0x40 <= byte[0] <= 0x7E:
            # A parameter or intermediate byte: the final byte is still to
            # come.
            continue
        if byte in CSI_FINALS or byte == b"~":
            return index
        # A byte that cannot end a sequence: this is not a CSI sequence at
        # all, so the "[" was a literal "[" the user typed.
        return None
    return None


# A lone ESC is ambiguous: it is either the Escape key or the first byte of
# an escape sequence such as "\x1b[A". Wait this long for the rest of the
# sequence before deciding that it is Escape.
ESC_TIMEOUT = 0.05


class KeyReader:
    """Turn a byte stream into one Key at a time.

    A single read from the terminal can return several keystrokes ("pv"), the
    first half of a multi-byte character, or the beginning of an escape
    sequence. Decoding the whole read as one key loses all of it -- "pv"
    becomes one unknown key and both keystrokes vanish. So the reader keeps a
    pending buffer and hands out one key at a time.
    """

    def __init__(self, fd, escape_timeout=ESC_TIMEOUT):
        self.fd = fd
        self.escape_timeout = escape_timeout
        self._buffer = b""
        # An incremental decoder holds the bytes of a character that arrived
        # split across two reads, so a multi-byte character is not lost.
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._partial = False

    def feed(self, data):
        """Add bytes read from the terminal to the pending buffer."""
        self._buffer += data

    def keys(self):
        """Every key that can be decoded from the buffer right now.

        Stops when the buffer holds only a partial key: the caller should
        read more bytes and feed them.
        """
        while True:
            key = self.next_key()
            if key is None:
                return
            yield key

    def next_key(self):
        """The next key, or None when the buffer holds an incomplete one."""
        if not self._buffer:
            return None
        if self._buffer.startswith(b"\x1b"):
            return self._escape_key()
        return self._utf8_key()

    # -- the two kinds of key ------------------------------------------------

    def _escape_key(self):
        """A key that starts with ESC.

        The escape branch never goes through the UTF-8 decoder: an escape
        sequence is not text. Only a complete sequence is decoded; a partial
        one waits for the rest, and a lone ESC becomes the Escape key once
        we know no more bytes are coming.
        """
        data = self._buffer
        if len(data) == 1:
            if self._more_coming():
                return None
            self._buffer = b""
            self._reset_partial()
            return Key("esc")
        if data.startswith(CSI_BYTES):
            final = csi_final(data)
            if final is not None:
                sequence = data[: final + 1]
                self._buffer = data[final + 1 :]
                self._reset_partial()
                return decode_sequence(sequence)
            # Not a sequence we know. Either the rest is still on its way,
            # or the "[" was a literal "[" the user typed.
            if self._more_coming():
                return None
            # Give the Escape key back and leave the "[" and whatever
            # follows as ordinary keys: consuming them would lose the
            # character the user typed.
            self._buffer = data[1:]
            self._reset_partial()
            return Key("esc")
        # ESC followed by something that is not a CSI: the ESC is Escape and
        # whatever follows is the next key.
        self._buffer = data[1:]
        self._reset_partial()
        return Key("esc")

    def _utf8_key(self):
        """One character, decoded incrementally.

        The incremental decoder keeps the bytes of a character that has not
        arrived in full yet, so a character split across two reads survives.
        """
        while self._buffer:
            byte = self._buffer[:1]
            name = CONTROL_KEYS.get(byte)
            if name is not None:
                self._buffer = self._buffer[1:]
                # A control key interrupts a half-decoded character. The
                # decoder still holds the bytes of it, and the *next*
                # keystroke would decode to garbage and be dropped.
                self._reset_partial()
                return Key(name)
            if byte == ESC_BYTES:
                # An escape sequence part-way through the buffer, behind a
                # half-decoded character. The character is garbage now; drop
                # it and let the escape branch decode the sequence.
                self._reset_partial()
                return self._escape_key()
            try:
                text = self._decoder.decode(byte)
            except UnicodeDecodeError:
                # Not valid UTF-8. Drop that byte only: the bytes after it
                # are still keys.
                self._decoder.reset()
                self._partial = False
                self._buffer = self._buffer[1:]
                return Key("unknown")
            if text:
                self._partial = False
                self._buffer = self._buffer[1:]
                return Key("char", text)
            # The character is incomplete: the decoder holds the bytes it has
            # seen and finishes them when the rest arrives.
            self._partial = True
            self._buffer = self._buffer[1:]
            if not self._buffer:
                return None
        return None

    def _more_coming(self):
        """True when more bytes are already waiting on the terminal."""
        if select is None:
            return False
        try:
            ready, _, _ = select.select([self.fd], [], [], self.escape_timeout)
        except (OSError, ValueError):
            return False
        return bool(ready)

    def _reset_partial(self):
        """Drop a half-decoded character, e.g. when an escape key interrupts."""
        if self._partial:
            self._decoder.reset()
            self._partial = False


def _root_section(item):
    """Which section of the root an item is listed under."""
    if item.action in (actions_mod.RUN_TUI, actions_mod.RUN_TUI_SPLIT):
        return ROOT_TOOLS
    if item.is_mode:
        return ROOT_GO_TO
    return ROOT_LAYERS


def _pad_cell(text, width):
    """`text` padded with spaces to `width` columns, measured without its colours."""
    return text + " " * max(0, width - table.visible_width(text))


def _fit_hint(hint, room):
    """The hint, cut to the phrases that fit in `room` columns.

    The trailing phrases go first, and they go whole: a phrase cut in half
    says less than the phrases before it, and it would cut a word. When not
    even the first phrase fits there is no hint at all. Never an ellipsis.
    """
    if not hint or room <= 0:
        return ""
    if table.visible_width(hint) <= room:
        return hint
    phrases = HINT_PHRASE.split(hint)
    for count in range(len(phrases) - 1, 0, -1):
        text = ", ".join(phrases[:count])
        if table.visible_width(text) <= room:
            return text
    return ""


def _first_that_fits(options, width):
    """The first option, joined with " · ", that fits in `width` columns.

    `options` is a ladder, widest first. A part that is empty is left out,
    so an option can name a key that is not there without a stray dot. The
    last option is returned even when it is too wide: the border cuts it.
    """
    text = ""
    for parts in options:
        text = " · ".join(part for part in parts if part)
        if width is None or table.visible_width(text) <= width:
            return text
    return text


class Overlay:
    def __init__(self, tree, context, out=None, visuals=None):
        self.tree = tree
        self.context = context
        self.out = out or sys.stdout
        # The look comes from the user's own Herdr theme, so it is loaded
        # once, here, and not per keystroke.
        self.visuals = visuals if visuals is not None else visuals_mod.load()
        self.palette = self.visuals.palette
        self.layer_id = "root"
        self.stack = []
        self.message = ""
        self.message_kind = "ok"
        self.input_prompt = None
        self.input_buffer = ""
        self.input_item = None
        # The first row on screen. The window moves over the rows of the
        # layer; it never moves past either end.
        self.scroll = 0
        # The filter in force, and the one being typed. The draft is what
        # the user is typing; the query is what has been accepted.
        self.filter_query = ""
        self.filter_draft = ""
        self.filtering = False
        # The navigatr, when it is open. It holds the tree of the session
        # and the cursor on it; the layers are untouched while it is.
        self.navigatr = None
        # Which spaces and tabs are folded in the navigatr, keyed by
        # (kind, id).
        #
        # The state lives here and not in the rows, because the rows are
        # rebuilt every time the navigatr is opened: a fold that lived in a
        # row would be forgotten the moment the user closed the navigatr and
        # opened it again. The key is the id, not the row's place, so a fold
        # survives the tree being rebuilt.
        #
        # A space or a tab that is not in here is open.
        self._folds = {}
        # The (kind, id) keys of the rows folded in this render. It is
        # computed once per render and read by the row composer.
        self._folded = set()
        # The rows with nothing under them, by `id()`, for this render: they
        # are leaves, whatever their kind.
        self._childless = set()
        # The rearranging: the mode, what is being carried, and which way a
        # pane would be split into the tab it is dropped into.
        self._rearranging = False
        self._carried = None
        self._split = navigatr_mod.SPLIT_DIRECTIONS[0]
        # What the root says about the session: the place of the pane that has
        # the focus and the agents' attention. It is read when the root is
        # shown (see `_read_root`), and a render only draws what was read.
        self.overview = navigatr_mod.Overview()
        # The custom layer: the user's own commands and the plugins'
        # actions. The rows are fetched when the layer is opened and kept
        # until it is opened again, so a render never costs a round trip.
        self.custom_entries = {}
        self.custom_error = ""
        self.custom_skipped = []
        # How many of the entries the layer ran out of keys for. They are
        # listed and findable, but no key runs them, so the layer says so.
        self.custom_unkeyed = 0
        # The items the tree had for the custom layer, kept: the rows that
        # are fetched are added to them, not put in their place.
        self.custom_base_items = None
        # The last fetch of the plugins' actions, kept: a toggle rebuilds the
        # layer's rows without a round trip.
        self.custom_fetch = None
        # How many of the layer's rows are the user's commands and the
        # plugins' actions: the layer says so when there are none.
        self.custom_count = 0
        # What the last render showed, so the frame can say where we are.
        self._view_total = 0
        self._view_budget = 0
        self._view_first = 0
        self.running = True
        self._stdin = sys.stdin
        # The program that is to replace the overlay, when a TUI key asked
        # for one. run() does it, once the terminal is restored: only the
        # overlay owns the terminal, so only it can give it away.
        self._handover = None

    # -- rendering ----------------------------------------------------------

    def _size(self):
        """Terminal size, with a sane fallback.

        A pty that has never had a window size set reports zero rows, and
        `os.get_terminal_size` may raise. Either way the overlay must still
        render its items, so a non-positive size becomes the default rather
        than an empty list.
        """
        columns, rows = 80, 24
        try:
            size = os.get_terminal_size(self.out.fileno())
            columns, rows = size.columns, size.lines
        except (OSError, ValueError):
            pass
        if columns <= 0:
            columns = 80
        if rows <= 0:
            rows = 24
        return columns, rows

    def render(self):
        rows, inner, frame = self._layout()
        layer = self.tree.layer(self.layer_id)
        if layer is None:
            return

        self.out.write("\x1b[H\x1b[2J")  # home, clear
        # The cursor is hidden while the overlay draws a list. Every line
        # it writes ends with a newline, so the cursor is parked on the
        # row *after* the frame -- outside the panel, where it blinks as
        # a block under the window and reads as a piece of the overlay
        # that was left behind.
        #
        # It is shown again when the user is typing -- in the input
        # state or in the filter -- and it is put where the typing is:
        # see `_cursor_home`.
        typing = self._typing_line(inner)
        self.out.write(SHOW_CURSOR if typing else HIDE_CURSOR)

        if frame:
            self.out.write(self._top_border(inner) + NL)

        body = self._body(layer, inner, rows, frame)
        detail = self._detail_region(inner, rows)
        if frame:
            # The frame fills the popup. The bottom border is on the last
            # row of the window, and the space between the borders is the
            # panel's body -- which is where the keys at the bottom of
            # Herdr's own navigation surface live, and where ours do too.
            body = self._fill_body(body, rows - FRAME_ROWS - len(detail))
            body = body + detail
        else:
            # Without a frame the hints are a line of their own, at the
            # bottom of the window, where they were before.
            body = self._fill_body(body, rows - PLAIN_ROWS)
            body.append(self._plain_footer(inner))
        for line in body:
            self.out.write(self._frame_row(line, inner, frame) + NL)

        if frame:
            self.out.write(self._bottom_border(inner) + NL)

        if typing:
            # The cursor belongs on the line the user is typing on, not
            # under the frame.
            self.out.write(self._cursor_home(inner, layer, frame))

        self.out.flush()
        if self.input_prompt is None:
            # The message is a reply to the key that was pressed, not a
            # permanent line: it is shown once.
            self.message = ""

    def _typing_line(self, inner):
        """The line the user is typing on, or "" when they are not typing.

        There are two: the input state (a rename, a new name) and the
        filter (the query that narrows the rows). Both are a line of
        text with the cursor at the end of it.
        """
        # The text comes from the same functions the body draws it with, so
        # the cursor is put at the end of what is on the screen. The input
        # line is not indented: the cursor was two columns too far right
        # when the two disagreed.
        if self.input_prompt is not None:
            prompt, separator, buffer = self._input_line(inner)
            return prompt + separator + buffer
        if self.filtering:
            prompt, separator, buffer = self._filter_text(inner)
            return prompt + separator + buffer
        return ""

    def _cursor_home(self, inner, layer, frame):
        """The escape sequence that puts the cursor on the typing line.

        Every line the overlay writes ends with a newline, so the cursor
        would be parked under the frame -- outside the panel, where it
        blinks as a block. When the user is typing, the cursor says
        where they are: at the end of what they have typed.
        """
        text = self._typing_line(inner)
        if not text:
            return ""
        # The first line of the body is the hint, and the typing line is
        # the one under it.
        hint = self._hint_text(layer)
        row = (2 if frame else 1) + (1 if hint else 0)
        column = (2 if frame else 1) + table.visible_width(text)
        return "\x1b[%d;%dH" % (row, column)

    def _hint_text(self, layer=None):
        """The hint line above the rows, whatever is on the screen."""
        if self.navigatr is not None:
            # The places tree has no hint: its title says what it is, and
            # the row is worth more as a row of the tree.
            return AGENTS_HINT if self._is_agents() else ""
        return layer.hint if layer is not None else ""

    def _detail_rows(self, rows=None):
        """How many rows the detail region takes.

        Only the navigatrs have one. A layer is a menu, and a menu has
        nothing to say about a row under a cursor it does not have.
        """
        if self.navigatr is None:
            return 0
        if rows is None:
            rows = self._size()[1]
        if rows < MIN_DETAIL_HEIGHT:
            return 0
        return DETAIL_ROWS

    def _plain_text(self, text):
        """Text from outside the plugin, without the escape sequences in it.

        A pane's title is set by whatever program runs in the pane, and
        Herdr reports it as it is -- so the label is not the only place
        the outside text reaches the terminal: the description of a row,
        the path in the detail region, the directory, the error the
        server sent and the message it answered with are all the same
        kind of thing. An escape sequence in any of them can move the
        cursor, clear the screen, or close the colour run of the band
        under the row and leave the row unreadable.

        Only the *outside* text is stripped. The overlay's own colours
        are applied after this, so they survive.
        """
        return table.strip_ansi(str(text))

    def _line(self, text, colour, inner, outside=False):
        """One line of the body: `text` cut to `inner` columns, in `colour`.

        `outside` is for text that did not come from the overlay -- a
        program's title, a message the server sent, a line of the user's
        own file. Its escape sequences are stripped first, so they cannot
        move the cursor or close the colour run of a band.
        """
        if outside:
            text = self._plain_text(text)
        return self._paint(truncate(text, inner), colour)

    def _detail_region(self, inner, rows):
        """The lines under the list: where the cursor is, and where it works.

        The path of the row under the cursor -- the space, the tab and the
        row's own name, in full -- and the directory it is in. The row
        cannot carry them: its own name is cut to fit and the directory is
        not in it at all.

        It is drawn only when `_budget` has left it room, so the render and
        the budget agree on whether it is there: a region drawn over rows the
        budget gave to the list pushes the cursor's row off the bottom.
        """
        if self.navigatr is None:
            return []
        if self._detail_rows(rows) == 0:
            return []
        items = self._navigatr_visible()
        if not items:
            return []
        row = items[min(self.navigatr.cursor, len(items) - 1)]
        lines = []
        # The path and the directory are the session's own data -- the
        # names of the space, the tab and the pane, and the directory the
        # pane is in -- so the escape sequences are stripped out of them
        # as well. A pane's title can hold one, and a cursor move in the
        # middle of this line pushes the frame's border out of the panel.
        if row.path:
            lines.append(self._line(row.path, self.palette.hint, inner, outside=True))
        if row.cwd:
            lines.append(self._line(row.cwd, self.palette.chord, inner, outside=True))
        elif row.kind in (navigatr_mod.WORKSPACE, navigatr_mod.TAB) and row.desc:
            # A space or a tab has no directory; what it holds goes here,
            # because its row only says what needs the user.
            lines.append(self._line(row.desc, self.palette.chord, inner, outside=True))
        while len(lines) < DETAIL_ROWS:
            lines.append("")
        return lines[:DETAIL_ROWS]

    def _fill_body(self, body, height):
        """The body, padded or cut to exactly `height` lines.

        The frame is the window, so the body has to be exactly as tall as
        the space between the two borders: a body that is shorter is padded
        with blank lines, and one that is longer is cut. A panel whose
        bottom border is half way down the popup leaves the keys in the
        middle of the window, which is where the user does not look for
        them.
        """
        if height <= 0:
            return []
        if len(body) > height:
            return body[:height]
        return body + [""] * (height - len(body))

    def _layout(self):
        """(rows, inner, frame) for the terminal as it is right now.

        A line exactly as wide as the terminal leaves the cursor in the last
        column, and the next character wraps it to column 0 of a new row:
        everything after it lands a column to the left. Every line is
        therefore capped one column short of the terminal's width.

        The frame is drawn *inside* that budget: its two borders are part
        of the line, so the content gets two columns less.
        """
        columns, rows = self._size()
        width = max(1, columns - 1)
        frame = self.visuals.frame and width >= MIN_FRAME_WIDTH
        inner = width - 2 if frame else width
        return rows, inner, frame

    def _body(self, layer, inner, rows, frame):
        """The lines inside the frame: the hint, the messages and the rows."""
        if self.navigatr is not None:
            return self._navigatr_body(inner, rows, frame)

        if self.input_prompt is not None:
            # The input state shows no list, so the frame has no position to
            # report: the badge of the layer we came from would be a lie
            # about a list that is not on the screen.
            self._view_total = 0
            self._view_budget = 0
            self._view_first = 0
            return self._input_body(layer, inner)

        items = self._visible_items(layer)
        lines = self._layer_chrome(layer, inner, items)

        # The rows that fit. The chrome is counted, not guessed: the frame's
        # two borders (or the plain footer) and the lines above are rows on
        # the screen too, and a row drawn over the bottom border would push
        # that border off the screen.
        #
        # Every row is measured, not only the visible ones: the columns then
        # stay where they are while the list scrolls, instead of jumping on
        # every step. The window is over the lines, not the items: the root
        # has headings and blank lines between its sections.
        body = self._layer_rows(layer, inner, items)
        budget = self._budget(rows, len(lines), frame)
        start, end = self._window(body, budget)
        self._view_total = len(body)
        self._view_budget = budget
        self._view_first = start + 1
        lines.extend(body[start:end])
        return lines

    def _layer_rows(self, layer, inner, items):
        """The lines the rows of a layer take, before the window is cut.

        The root is not a table: it is sections, and its tools are cells.
        Every other layer is one line per row.
        """
        if layer is self.tree.root:
            return self._root_rows(items, inner)
        table_rows = [self._item_row(item) for item in items]
        return table.render(table_rows, ITEM_COLUMNS, inner, indent=ROW_INDENT)

    def _root_rows(self, items, inner):
        """The root's lines: its sections, each under a title.

        `layers` and `go to` share one set of columns, so their descriptions
        and hints line up across both sections. `tools` is a line of cells,
        several to a line: a tool is a key and a name, and a line for each
        would take most of the screen.

        A section with nothing left in it -- after the filter, or because
        the user's file has no tools -- is not drawn. A blank line goes
        between two sections that are drawn.
        """
        sections = {ROOT_LAYERS: [], ROOT_GO_TO: [], ROOT_TOOLS: []}
        for item in items:
            sections[_root_section(item)].append(item)

        listed = sections[ROOT_LAYERS] + sections[ROOT_GO_TO]
        widths = self._root_widths(listed, inner)
        shifted = self._splits_are_shifted(inner)
        blocks = (
            (ROOT_LAYERS, [self._root_row(item, widths, inner) for item in sections[ROOT_LAYERS]]),
            (ROOT_GO_TO, [self._root_row(item, widths, inner) for item in sections[ROOT_GO_TO]]),
            (ROOT_TOOLS, self._tool_lines(sections[ROOT_TOOLS], inner, shifted)),
        )
        lines = []
        for title, block in blocks:
            if not block:
                continue
            if lines:
                lines.append("")
            note = SPLIT_NOTE if title == ROOT_TOOLS and shifted else ""
            lines.append(self._section_heading(title, note, inner))
            lines.extend(block)
        return lines

    def _root_widths(self, items, inner):
        """(key, icon, description, hint) widths of the root's rows.

        The key, the icon and the description are measured over every row
        that is listed, so the columns are the same whatever the filter
        leaves. What gives way when the row is narrow is decided in this
        order: the hint first (it is shortened, then dropped), the glyph
        next, and the description last, because the label is what the row
        is for. The icon column is not there at all when no row has a glyph,
        so the gap that goes with it is not counted either.
        """
        cells = [self._item_row(item) for item in items]
        key = max([table.visible_width(cell[0]) for cell in cells] or [0])
        icon = max([table.visible_width(cell[1]) for cell in cells] or [0])
        desc = max([table.visible_width(cell[2]) for cell in cells] or [0])
        base = table.visible_width(ROW_INDENT) + key
        keep_icon = bool(icon) and (
            base + table.GAP + icon + table.GAP + desc <= inner
        )
        start = base + table.GAP + icon if keep_icon else base
        desc = max(1, min(desc, inner - start - table.GAP))
        hint = inner - (start + table.GAP + desc + table.GAP)
        return key, (icon if keep_icon else 0), desc, hint

    def _root_row(self, item, widths, inner):
        """One row of `layers` or `go to`: key, icon, description, hint."""
        key_w, icon_w, desc_w, hint_room = widths
        key, icon, desc, _chord, _note = self._item_row(item)
        parts = [_pad_cell(key, key_w)]
        if icon_w:
            parts.append(_pad_cell(icon, icon_w))
        parts.append(_pad_cell(truncate(desc, desc_w), desc_w))
        line = ROW_INDENT + (" " * table.GAP).join(parts)
        # A go-to row has no hint of its own: the column says what the
        # navigatr holds, so the row carries the summary the navigatr shows.
        text = self._go_to_summary(item) if item.is_mode else item.hint
        hint = _fit_hint(self._plain_text(text), hint_room)
        if hint:
            line += " " * table.GAP + "%s%s%s" % (self.palette.hint, hint, self.palette.reset)
        return truncate(line.rstrip(), inner)

    def _go_to_summary(self, item):
        """What a go-to row says about the session, from the last read of the root.

        The places row says what the tree holds, the agents row what the agents
        are doing: the same counts the navigatr shows when it is opened.
        """
        if item.action == tree_mod.NAVIGATR_ACTION:
            return self.overview.places
        if item.action == tree_mod.AGENTS_ACTION:
            return self.overview.agents
        return ""

    def _splits_are_shifted(self, inner):
        """True when the tools heading can say the splits, for all of them.

        That is when every tool has a key and a split, and the split is the
        key in upper case: "shift = in a split" then says it for every cell.
        The heading needs the room for the note beside its title. When it
        has not, the cells say their own splits, and nothing is lost.
        """
        tools = self.tree.tui
        if not tools:
            return False
        for entry in tools:
            if not entry.key or not entry.split_key:
                return False
            if entry.split_key != entry.key.upper():
                return False
        needed = (
            table.visible_width(ROW_INDENT + ROOT_TOOLS)
            + table.GAP
            + table.visible_width(SPLIT_NOTE)
            + 1
        )
        return needed <= inner

    def _tool_lines(self, items, inner, shifted):
        """The tools that are shown, as cells, wrapped onto lines.

        A cell is never cut to make a line fit: a cell that does not fit
        starts the next line. The cells are in the order of the entries.
        """
        shown = set(item.value for item in items)
        budget = inner - table.visible_width(ROW_INDENT)
        cells = []
        for place, entry in enumerate(self.tree.tui):
            if str(place) not in shown:
                continue
            cell = self._tool_cell(entry, shifted, split=True)
            if table.visible_width(cell) > budget:
                # A split that does not fit beside the name goes first: a
                # cell cut in half says less than a cell without its split.
                cell = self._tool_cell(entry, shifted, split=False)
            cells.append(cell)
        lines = []
        line = ""
        for cell in cells:
            if not line:
                line = cell
            elif table.visible_width(line) + CELL_GAP + table.visible_width(cell) <= budget:
                line += " " * CELL_GAP + cell
            else:
                lines.append(line)
                line = cell
        if line:
            lines.append(line)
        return [truncate(ROW_INDENT + line, inner) for line in lines]

    def _tool_cell(self, entry, shifted, split):
        """One tool: its key, its glyph and name, and its split when it is asked for.

        The split is asked for when the heading does not say it (`shifted`),
        and when the cell has the room (`split`).
        """
        parts = []
        if entry.key:
            parts.append("%s%s%s" % (self.palette.accent, entry.key, self.palette.reset))
        icon = self.visuals.tui_icon(entry.icon)
        name = self._plain_text(entry.name)
        parts.append("%s %s" % (icon, name) if icon else name)
        if split and entry.split_key and not shifted:
            parts.append(
                "%s%s%s %ssplit%s"
                % (
                    self.palette.accent, entry.split_key, self.palette.reset,
                    self.palette.hint, self.palette.reset,
                )
            )
        return (" " * table.GAP).join(parts)

    def _section_heading(self, title, note, inner):
        """A section's title, in the heading style, and its note at the right.

        The note is only given when it fits beside the title (`_splits_are_shifted`
        checks that before it is asked for).
        """
        heading = "%s%s%s%s%s" % (
            ROW_INDENT, self.palette.accent, self.palette.bold, title, self.palette.reset,
        )
        if not note:
            return heading
        gap = inner - table.visible_width(ROW_INDENT + title) - table.visible_width(note) - 1
        return heading + " " * gap + "%s%s%s" % (self.palette.hint, note, self.palette.reset)

    def _navigatr_body(self, inner, rows, frame):
        """The lines of the navigatr: the tree of the session, in the frame.

        The chrome is counted against the screen exactly as it is for a
        layer, so the frame's bottom border is never pushed off it.
        """
        items = self._navigatr_visible()
        lines = self._navigatr_chrome(inner, items)

        budget = self._budget(rows, len(lines), frame)
        start, end = self._navigatr_window(items, budget)
        self._view_total = len(items)
        self._view_budget = budget
        self._view_first = start + 1

        # The rows are composed one by one, not measured into columns.
        #
        # The aligned table renderer is for the layers, where the columns
        # SHOULD line up. A tree is the opposite: the indentation IS the
        # alignment, so every row has a different width and a table would
        # only flatten the tree back into a wall of labels.
        #
        # The agents list is flat, so it is composed by another composer:
        # no tree markers, no kind glyph, and the status is spelled out.
        numbers = self._navigatr_numbers(items)
        if self._is_agents():
            lines.extend(
                self._agent_line(row, index, inner, numbers.get(index, ""))
                for index, row in list(enumerate(items))[start:end]
            )
            return lines
        here = self._here(items)
        lines.extend(
            self._navigatr_line(
                row, index, inner, numbers.get(index, ""), here=index == here
            )
            for index, row in list(enumerate(items))[start:end]
        )
        return lines

    def _is_agents(self):
        """True when the open navigatr is the agents list."""
        return (
            self.navigatr is not None
            and self.navigatr.kind == navigatr_mod.AGENTS
        )

    def _navigatr_numbers(self, rows):
        """The rows that are numbered 1-9, in the order they are shown.

        In the places tree only the spaces are numbered: the point is to
        jump between them, and a number on every row would be noise. In the
        agents list every row is an agent, so every row is numbered.

        The numbers follow the FILTER, so a number always names a row the
        user can actually see - and the number is drawn on the row, so
        there is nothing to memorise.
        """
        numbers = {}
        count = 0
        agents = self._is_agents()
        for index, row in enumerate(rows):
            if not agents and row.kind != navigatr_mod.WORKSPACE:
                continue
            count += 1
            if count > 9:
                break
            numbers[index] = "%d" % count
        return numbers

    def _navigatr_chrome(self, inner, items):
        """The lines around the tree: the hint, the filter and the errors.

        The navigatr has the same chrome as a layer -- the same hint line,
        the same filter line, the same messages -- so it reads as the same
        program rather than as something else that happens to be drawn in
        the same frame.
        """
        lines = self._chrome_lines(self._hint_text(), inner, items)

        error = self.navigatr.error if self.navigatr is not None else ""
        if error:
            lines.append(self._line(error, self.palette.err, inner, outside=True))
        elif not items and not self._query():
            # Nothing at all: say so plainly, rather than showing an empty
            # box that looks like a broken overlay.
            empty = (
                "no agents in this session"
                if self._is_agents()
                else "no workspaces in this session"
            )
            lines.append(self._line(empty, self.palette.err, inner))
        return lines

    def _fold_key_of(self, row):
        """The key a row's fold is kept under, or None when it cannot fold.

        A space and a tab fold; a pane is a leaf, and so is a space or a tab
        with nothing under it (a marker on it would promise rows that are
        not there). The key is the kind and the id, so a space and a tab
        can never share one.
        """
        if id(row) in self._childless:
            return None
        if row.kind == navigatr_mod.WORKSPACE:
            return (row.kind, row.params.get("workspace_id", ""))
        if row.kind == navigatr_mod.TAB:
            return (row.kind, row.params.get("tab_id", ""))
        return None

    def _is_folded(self, row):
        """True when the row's children are hidden.

        A space or a tab is open until it is folded: the navigatr opens
        with the whole tree in view and the cursor on the current pane.
        """
        key = self._fold_key_of(row)
        if key is None:
            return False
        return self._folds.get(key, False)

    def _hides_lone_tab(self):
        """True when the tab that is its space's only child is not drawn.

        The lone tab says nothing its space does not, so its panes are drawn
        one level up. While rearranging it is drawn: a tab is a drop target.
        """
        return not self._rearranging

    def _hides_tab(self, row):
        """True when the row is a tab the view does not draw.

        A lone tab says nothing its space does not, and a single tab (one
        pane) goes where its pane goes: either way the pane stands for it.
        """
        return (
            row.kind == navigatr_mod.TAB
            and (row.lone or row.single)
            and self._hides_lone_tab()
        )

    def _display_depth(self, row):
        """How far the row is indented: one level less under a hidden tab."""
        if (
            row.kind == navigatr_mod.PANE
            and (row.lone or row.single)
            and self._hides_lone_tab()
        ):
            return max(0, row.depth - 1)
        return row.depth

    def _row_label(self, row):
        """The row's name: a pane that stands for its tab is named after both."""
        label = self._plain_text(row.label)
        if (
            row.kind == navigatr_mod.PANE
            and row.single
            and row.tab_label
            and self._hides_lone_tab()
        ):
            return "%s · %s" % (self._plain_text(row.tab_label), label)
        return label

    def _is_stop(self, row):
        """True when the cursor stops on the row.

        Every place `enter` goes is a pane: a space or a tab goes to one of
        its panes, which has a row of its own. So the cursor stops on the
        panes, and on a space or a tab only when it is the way in: folded,
        or with nothing under it. While rearranging every row is a stop: a
        tab is picked up, and a space is put down on.
        """
        if self._rearranging or self._is_agents():
            return True
        if row.kind not in (navigatr_mod.WORKSPACE, navigatr_mod.TAB):
            return True
        key = self._fold_key_of(row)
        return key is None or key in self._folded

    def _snap_cursor(self, rows, direction=1):
        """Put the cursor on a stop: the nearest one in `direction`, else the other way."""
        cursor = self.navigatr.cursor
        if not rows or self._is_stop(rows[cursor]):
            return
        for step in (direction, -direction):
            index = cursor + step
            while 0 <= index < len(rows):
                if self._is_stop(rows[index]):
                    self.navigatr.cursor = index
                    return
                index += step

    def _folded_rows(self, rows):
        """The rows of the tree as the folds show them.

        A folded row stays -- it says the space or the tab is there, and
        the numbers aim at the spaces -- and the rows under it go. A lone
        tab is not drawn and its panes are, one level up.

        **A filter suspends the folds**: a place the filter cannot reach is
        a place the user cannot go. The folds come back when it is cleared.
        """
        self._childless = {
            id(row)
            for index, row in enumerate(rows)
            if index + 1 >= len(rows) or rows[index + 1].depth <= row.depth
        }
        folding = not self._query()
        hide_lone = self._hides_lone_tab()
        self._folded = set()
        out = []
        hidden_below = None
        for row in rows:
            if hidden_below is not None and row.depth > hidden_below:
                continue
            hidden_below = None
            if hide_lone and self._hides_tab(row):
                continue
            out.append(row)
            if folding and self._is_folded(row):
                self._folded.add(self._fold_key_of(row))
                hidden_below = row.depth
        return out

    def _navigatr_visible(self):
        """The navigatr's rows, narrowed by the filter, cursor clamped.

        **The filter keeps the structure.** A space or a tab row is shown
        when one of the rows under it survived the filter: a tree without
        its headings is a list, and the list is what the agents navigatr is
        for.

        The cursor is clamped here, every time the rows are asked for: the
        filter can shrink the list under it, and a cursor past the end of
        the list points at nothing.
        """
        if self.navigatr is None:
            return []
        query = self._query().lower()
        rows = self._folded_rows(self.navigatr.rows)
        keep = [query in row.search.lower() for row in rows]
        if not all(keep):
            # A heading survives when one of the rows under it does. The
            # rows are a flat list in tree order, so a row's parent is
            # the nearest row above it with a smaller depth.
            for index in range(len(rows) - 1, -1, -1):
                parent = self._navigatr_parent(rows, index)
                if parent >= 0 and keep[index]:
                    keep[parent] = True
        visible = [row for row, shown in zip(rows, keep) if shown]
        self.navigatr.cursor = (
            max(0, min(self.navigatr.cursor, len(visible) - 1)) if visible else 0
        )
        # A fold, a number or the end of the rearranging can leave the cursor
        # on a heading: it goes on to the first pane under it.
        self._snap_cursor(visible)
        return visible

    def _navigatr_parent(self, rows, index):
        """The index of the row's parent, or -1 for a top-level row.

        The tree is a flat list of rows in tree order, so a row's parent
        is the nearest row above it with a smaller depth.
        """
        depth = self._display_depth(rows[index])
        for candidate in range(index - 1, -1, -1):
            if self._display_depth(rows[candidate]) < depth:
                return candidate
        return -1

    def _here(self, rows):
        """The index of the row that says where the session is, or -1.

        The current space, tab and pane are all marked current; the mark
        goes on the deepest of them that is drawn, so a folded space still
        says "you are in here" and an open one says which pane.
        """
        here = -1
        for index, row in enumerate(rows):
            if row.current:
                here = index
        return here

    def _cursor_to_the_first_match(self):
        """Put the cursor on the first row the filter matched.

        The filter keeps the structure, so the list under it is longer
        than the list of matches: the space and the tab above a pane that
        matched are shown as well, so the user can see where the pane
        is. The cursor goes to what matched.
        """
        if self.navigatr is None:
            return
        query = self.filter_query.lower()
        if not query:
            return
        for index, row in enumerate(self._navigatr_visible()):
            if query in row.search.lower():
                self.navigatr.cursor = index
                return

    def _navigatr_window(self, items, budget):
        """The slice of the tree on screen, with the cursor in the window.

        The cursor is the position here, so the window follows it: it moves
        when the cursor would otherwise be off the screen, and it never
        moves past either end.
        """
        limit = max(0, len(items) - budget)
        start = max(0, min(self.scroll, limit))
        cursor = self.navigatr.cursor if self.navigatr is not None else 0
        if cursor < start:
            start = cursor
        elif cursor >= start + budget:
            start = cursor - budget + 1
        start = max(0, min(start, limit))
        self.scroll = start
        return start, start + budget

    def _move_cursor(self, delta):
        """Move the cursor by `delta` stops, and stop at either end.

        A heading the cursor does not stop on is passed over: `j` from the
        last pane of a space goes to the first pane of the next one.
        """
        if self.navigatr is None:
            return
        items = self._navigatr_visible()
        if not items or not delta:
            return
        step = 1 if delta > 0 else -1
        cursor = self.navigatr.cursor
        for _ in range(abs(delta)):
            index = cursor + step
            while 0 <= index < len(items) and not self._is_stop(items[index]):
                index += step
            if not 0 <= index < len(items):
                break
            cursor = index
        self.navigatr.cursor = cursor

    def _navigatr_line(self, row, index, width, number="", here=False):
        """One row of the tree, as ONE composed line.

        From the left: the "you are here" column, the cursor, the number of
        a space, the indentation, the fold marker of a space or a tab (a
        pane has none) and the name. On the right, what the row holds that
        needs the user: a space (and a folded tab) counts its agents by
        state, a pane names its agent and its state. The counts of tabs and
        panes are in the detail region; the row says what needs you.

        There are no branch connectors: three levels read by indentation,
        and the connectors were a third of a narrow row.
        """
        on_band = self.navigatr is not None and index == self.navigatr.cursor
        # A row on the band is ONE run: the reset that closes a colour
        # closes the background too, so no part of a band row closes its
        # colour. The band is closed once, at the end of the row, by `_band`.
        close = not on_band
        # The number has a slot of its own, two columns wide, there whether
        # the row has a number or not: the names march with the depth.
        number_slot = self._paint(
            "%s " % number if number else "  ",
            self._row_colour(self.palette.chord, on_band),
            close,
        )
        key = self._fold_key_of(row)
        if key is None:
            fold = "  "
        else:
            folded = key in self._folded
            glyph = (
                self.visuals.marker("collapsed") or DEFAULT_COLLAPSED
                if folded
                else self.visuals.marker("branch") or DEFAULT_BRANCH
            )
            fold = self._paint(
                glyph, self._row_colour(self.palette.hint, on_band), close
            ) + " "
        prefix = "%s%s%s%s" % (
            ROW_INDENT,
            number_slot,
            "  " * self._display_depth(row),
            fold,
        )
        # The label is the session's own data: a pane title can hold an
        # escape sequence, so it is stripped -- only the label, because the
        # overlay's own colours are applied after.
        label = self._row_label(row)

        # The right-hand parts: (text, priority, head, colour, right). The
        # highest priority is given up first, and only when the name would
        # otherwise be cut below TREE_LABEL_FLOOR columns: the state is what
        # the row is for, and a long title gives up its tail before it.
        parts = []
        if row.kind == navigatr_mod.PANE:
            if row.desc:
                parts.append(
                    (
                        "  %s" % self._plain_text(row.desc),
                        1,
                        False,
                        self._row_colour(self.palette.hint, on_band),
                        True,
                    )
                )
            if row.status:
                category = navigatr_mod.status_category(row.status)
                colour = self._row_colour(self.visuals.status_colour(category), on_band)
                glyph = self.visuals.status_icon(category)
                if glyph:
                    parts.append(("  %s" % glyph, 0, False, colour, True))
                parts.append(
                    (" %s" % category.ljust(STATUS_WORD_WIDTH), 2, False, colour, True)
                )
        elif row.kind == navigatr_mod.WORKSPACE or key in self._folded:
            # The tally: the agents under the row, by state, the urgent
            # ones first. The least urgent is given up first.
            for order, (category, count) in enumerate(row.tally):
                glyph = self.visuals.status_icon(category)
                text = "%s%d" % (glyph, count) if glyph else "%d %s" % (count, category)
                parts.append(
                    (
                        ("  " if order == 0 else " ") + text,
                        order,
                        False,
                        self._row_colour(self.visuals.status_colour(category), on_band),
                        True,
                    )
                )
        # One column is kept free at the right, so the state does not touch
        # the frame. The band still runs to the edge.
        room = max(1, width - 1)
        label, kept = self._fit_row(prefix, label, parts, room, floor=TREE_LABEL_FLOOR)
        used = table.visible_width(prefix) + table.visible_width(label)
        line = "%s%s%s" % (
            prefix,
            self._paint(
                label,
                self._row_colour(self._name_colour(row, index, here), on_band),
                close,
            ),
            self._draw_parts(kept, used, room, close),
        )
        # A row is one line, at most as wide as the frame's inside: a line
        # as wide as the terminal wraps. The cut does not close the colour
        # run on a band row: the band is closed once, at the end.
        return self._band(
            table.truncate(line, room, close=not on_band), width, on_band
        )

    def _here_colour(self):
        """The colour of the name of the row the session is on.

        The cursor is the band; where the session is, is the name: the
        accent, bold and underlined, so it is found again after the cursor
        has moved, and a focused space stands apart from the other spaces.
        """
        return self.palette.accent + self.palette.bold + self.palette.underline

    def _name_colour(self, row, index, here=False):
        """The colour a row's name is drawn in.

        **The three tiers of the tree are told apart by their colour, not
        only by their markers.** The space is the section title and is in
        the accent; the tab is the group heading and is muted; the pane is
        the item the user jumps to and is in the plain colour.

        Without it the three of them are a wall of labels in the same
        colour, and the eye has to work out the structure of the tree row
        by row -- which is the one thing a tree is for.

        A tab that is a destination -- one whose space is gone, and which
        is therefore the only row that names that place -- is not a
        heading, and it is drawn like the pane it is: it is a place.
        """
        if here:
            return self._here_colour()
        if row.kind == navigatr_mod.WORKSPACE:
            # A space is a section: the loudest thing on its own branch.
            return self.palette.accent + self.palette.bold
        if row.kind == navigatr_mod.TAB and row.depth > 0:
            # A tab in a space is the group heading: it recedes. A tab whose
            # space is gone is the only row naming that place, so it is not.
            return self.palette.hint
        return ""

    def _agent_line(self, row, index, width, number=""):
        """One row of the agents list, as ONE composed line.

        The list is flat: no tree markers, no branch, no indentation. Every
        row is an agent, so a kind glyph on every row would be noise.

        The status is a glyph *and* a word. The glyph alone needs the
        vocabulary to be read, and the word alone needs the eye to read
        seven characters on every row. The word is the category itself:
        blocked, working, done, idle or unknown.

        The row is marked when it is the agent that is focused, the same
        way the tree marks the space, tab and pane that are current: the
        marker is not decoration, it says which one you are on.
        """
        on_band = self.navigatr is not None and index == self.navigatr.cursor
        # A row on the band is ONE run: the reset that closes a colour
        # closes the background too. The marker of the focused agent is
        # painted inside the row, so it must not close its own colour
        # there -- a reset after it ended the band, and the rest of the
        # row was drawn in the panel's background colour on the
        # terminal's own background: invisible.
        close = not on_band
        category = navigatr_mod.status_category(row.status)
        glyph = self.visuals.status_icon(category)
        # The status is the thing the eye should go to: an agent that is
        # blocked wants the user now. So the status is the one thing in
        # the list that is not a shade of the accent.
        status_colour = self.visuals.status_colour(category)
        # The number has a slot of its own, two columns wide, and the slot
        # is there whether the row has a number in it or not: a row with
        # no number must not shift the rest of the row. The status is a
        # column -- that is what makes it scannable -- and a column that
        # moves two columns to the left after the ninth agent is not a
        # column.
        #
        # The number is also the identity of the row, and the footer
        # promises the keys that name it, so it is not given up when the
        # row is narrow: the name of the agent is cut instead.
        number_slot = self._paint(
            "%s " % number if number else "  ",
            self._row_colour(self.palette.chord, on_band),
            close,
        )
        # The slot carries its own space, so the head starts in the same
        # column whether the row has a number in it or not.
        prefix = "%s%s" % (ROW_INDENT, number_slot)
        # The label is the session's own data, so the colour runs are
        # stripped out of it: only out of the label, because the overlay's
        # own colours have to survive.
        label = self._plain_text(row.label)
        # The description is where the agent is: a dependent element, and
        # the first to go. It is drawn in the dimmed accent, a step
        # brighter than the counts in the tree: the place is worth more
        # than a count of things.
        #
        # It is the session's own data too -- the names of the space and
        # the tab -- so it is stripped like the label is.
        desc = "  %s" % self._plain_text(row.desc) if row.desc else ""

        # The parts are listed in the order they are drawn: the glyph and
        # the word before the label, the description after it. Their
        # priorities are the order they are given up in: the location
        # first, then the word -- which is eight columns and the glyph is
        # one -- and then the glyph itself. The name of the agent is the
        # last thing to lose anything: it is the row.
        parts = []
        if glyph:
            parts.append(
                ("%s " % glyph, 0, True, self._row_colour(status_colour, on_band), False)
            )
        if category:
            # The word is padded to the width of the longest one, so the
            # words line up and the colours form a column. The vocabulary
            # is fixed -- blocked, working, done, idle, unknown -- so the
            # width is too.
            parts.append(
                (
                    "%s " % category.ljust(STATUS_WORD_WIDTH),
                    1,
                    True,
                    self._row_colour(status_colour, on_band),
                    False,
                )
            )
        if desc:
            parts.append(
                (
                    desc,
                    2,
                    False,
                    self._row_colour(self.palette.chord, on_band),
                    True,
                )
            )
        # The number is in the prefix, in a slot of its own, so there is
        # no number to give up here.
        label, kept = self._fit_row(prefix, label, parts, width)
        head = "".join(
            self._paint(part[0], part[3], close) for part in kept if part[2]
        )
        line = "%s%s%s" % (
            prefix,
            head,
            self._paint(
                label,
                self._row_colour(self._here_colour() if row.current else "", on_band),
                close,
            ),
        )
        # The location goes at the right-hand end of the row, so the
        # places line up and the eye can compare them.
        used = (
            table.visible_width(prefix)
            + table.visible_width(head)
            + table.visible_width(label)
        )
        tail = self._draw_parts(
            [part for part in kept if not part[2]], used, width, close
        )
        return self._band(
            table.truncate(line + tail, width, close=not on_band), width, on_band
        )

    def _fit_row(self, before, label, parts, width, floor=None):
        """The parts of a row that fit in `width` columns.

        `before` is the fixed text at the left of the row. `parts` is a
        list of (text, priority, head, colour, right): the text is drawn
        in the order the list is in, `priority` says what is given up
        first -- the highest number goes first -- `head` says whether the
        part is drawn before the label or after it, `colour` is the
        escape sequence the part is drawn in, and `right` says whether
        the part is drawn at the right-hand end of the row instead of
        after the label.

        A part at the right-hand end is the one that makes a column: the
        status glyphs of a whole list line up, so the eye can scan them
        instead of reading every row. It is drawn last, in the space
        that is left over, and it is given up before anything else when
        the row does not fit.

        The number is not here: it is in a column of its own, in the
        prefix, so it is never given up and the names of the rows march
        with the depth of the tree.

        `floor` keeps the parts and cuts the label instead, as long as the
        label keeps that many columns (or all of itself, when it is
        shorter): the tree's state outlasts the tail of a long title.

        Returns (label, kept): the label that fits, and the parts that
        survived, in the order they are drawn.
        """
        kept = [part for part in parts if part[0]]
        if floor is not None:
            label_room = min(table.visible_width(label), floor)

            def measure():
                return (
                    table.visible_width(before)
                    + label_room
                    + sum(table.visible_width(part[0]) for part in kept)
                )

            while kept and measure() > width:
                kept.remove(max(kept, key=lambda part: part[1]))
            room = width - table.visible_width(before)
            room -= sum(table.visible_width(part[0]) for part in kept)
            return table.truncate(label, max(1, room)), kept

        def measure():
            return (
                table.visible_width(before)
                + table.visible_width(label)
                + sum(
                    table.visible_width(part[0])
                    for part in kept
                    if part[2]
                )
                + sum(
                    table.visible_width(part[0])
                    for part in kept
                    if not part[2]
                )
            )

        while kept and measure() > width:
            # The part with the highest priority is the one that goes.
            worst = max(kept, key=lambda part: part[1])
            kept.remove(worst)

        room = width - table.visible_width(before)
        room -= sum(table.visible_width(part[0]) for part in kept)
        return table.truncate(label, max(1, room)), kept

    def _draw_parts(self, parts, used, width, close=True):
        """The parts of a row, drawn in the right places.

        A part marked `right` goes at the right-hand end of the row, in
        the space that is left over: that is what makes a column of
        them. The parts that are not marked are drawn after the label,
        in the order they are given.

        `used` is the width of what has already been drawn -- the
        marker, the number and the label -- so the gap is the space that
        is really left.
        """
        middle = [part for part in parts if not part[4]]
        right = [part for part in parts if part[4]]
        text = "".join(self._paint(part[0], part[3], close) for part in middle)
        if not right:
            return text
        taken = (
            used
            + table.visible_width(text)
            + sum(table.visible_width(part[0]) for part in right)
        )
        gap = max(0, width - taken)
        return "%s%s%s" % (
            text,
            " " * gap,
            "".join(self._paint(part[0], part[3], close) for part in right),
        )

    def _band(self, line, width, on_band):
        """The row, on the band under the selected row.

        The band is the accent, and it is the full width of the panel:
        Herdr's own navigation surface draws the selected row that way,
        and it is the clearest statement of "this is the one you are on"
        a terminal can make.

        The line is padded to the full width *inside* the band, so the
        band is a band and not a stripe behind the words.

        **The band is a background, and the reset that closes a colour
        closes the background too.** So the row on the band is ONE run:
        the band opens it and the band closes it, here. Every part of
        the row is drawn without closing its own colour -- that is what
        `close` says to `_paint` -- so there is no reset inside the row
        to end the band early, and the text after it would be drawn in
        the panel's background colour on the terminal's own background:
        invisible, with a short stripe of band left behind.
        """
        if not on_band:
            return line
        padded = line + " " * max(0, width - table.visible_width(line))
        return "%s%s%s" % (self.palette.selection(), padded, self.palette.reset)

    def _row_colour(self, colour, on_band):
        """The colour a part of the row is drawn in.

        On the selected row every part is drawn in the panel's background
        colour, because the band under it is the accent: light text on a
        light band is unreadable, and Herdr's own navigation surface does
        exactly this.
        """
        if on_band:
            return self.palette.on_selection()
        return colour

    def _paint(self, text, colour, reset=True):
        """The text in the colour, with the colour closed again.

        A colour that is opened and not closed runs on into everything
        after it: the tree markers, the glyph and the name of the row
        under the cursor were all drawn in the accent once, because the
        cell did not close the run. So every colour the overlay opens is
        closed here, in one place.

        A row on the band is the exception: the band is a *background*,
        and the reset that closes a colour closes the background too, so
        the band would end at the first part of the row. The parts of a
        band row are all in the same colour, so they are not closed
        between them: the band is closed once, at the end of the row.
        """
        if not text or not colour:
            return text
        if not reset:
            return "%s%s" % (colour, text)
        return "%s%s%s" % (colour, text, self.palette.reset)

    def _input_body(self, layer, inner):
        """The lines of the input state: the prompt and what is being typed."""
        lines = []
        if layer.hint:
            lines.append(
                self._line(ROW_INDENT + layer.hint, self.palette.hint, inner, outside=True)
            )
        prompt, separator, buffer = self._input_line(inner)
        lines.append(
            "%s%s%s%s%s%s%s"
            % (
                self.palette.accent,
                prompt,
                self.palette.reset,
                separator,
                self.palette.bold,
                buffer,
                self.palette.reset,
            )
        )
        # Enter confirms and Escape cancels: the hint names the keys that
        # do that, and only those.
        lines.append(
            self._line("enter to confirm · esc to cancel", self.palette.hint, inner)
        )
        return lines

    def _layer_chrome(self, layer, inner, items):
        """The lines around the rows of a layer, the custom layer's included.

        On the root, the context line comes first. Then the hint, the filter
        and the messages, and then, for the custom layer, what it has to say
        for itself: that there is nothing to run, that the plugins' actions
        could not be read, or that some of them were left out. Those lines
        are rows on the screen like any other, so they have to be in the count
        that decides how many rows fit -- otherwise the window is k rows too
        large and the last k rows can never be scrolled into view.
        """
        hint = layer.hint if layer is not None else ""
        lines = self._chrome_lines(hint, inner, items)
        if layer is self.tree.root:
            # The root's first row says where the overlay is. It is chrome,
            # not a row of the list, so it stays on the screen when the list
            # scrolls.
            lines[0:0] = self._context_lines(inner)
        if self.layer_id == custom_mod.LAYER_ID:
            lines.extend(self._custom_lines(inner, items))
        return lines

    def _read_root(self):
        """Read the session for the root: where the focus is, and the agents.

        A read is the focus and the session (one `session.snapshot` call), made
        once each time the root is shown: when the overlay opens, and on every
        return to it. The focus is re-read the way the overlay re-reads it
        after an action (`Context.refresh`), so the place is the pane that has
        the focus at this read. The read is also the check an action makes: a
        workspace or tab that moved since the last check closes the overlay, and
        then the root draws no context line. The check has to come before the
        refresh moves the baseline, or a move nothing else checked (an executor
        that raised after it moved the workspace, a jump that errored after the
        server applied it) would become the baseline and stay open on the old
        workspace's keyboard.

        A workspace or tab the open could not name (None) has nothing to be
        compared with, so the read adopts the place that has the focus and
        does not close: a pane read that failed at open would otherwise close
        the overlay on its first root read.

        It is not made by a render, which happens on every keystroke -- a
        socket round trip per keystroke would make the overlay feel like it
        is lagging.
        """
        if self.context.workspace_id is None or self.context.tab_id is None:
            self.context.refresh()
        elif self._left_the_context():
            self.running = False
            self.overview = navigatr_mod.Overview()
            return
        self.overview = navigatr_mod.overview(self.context.client, self.context.pane_id)

    def _context_lines(self, inner):
        """The root's first row and the blank line under it, or nothing.

        Nothing when the session could not be read, or there is no place and
        no agent to say: the root then starts with its first section, as it
        does without a session.
        """
        line = self._context_line(inner)
        return [line, ""] if line else []

    def _context_line(self, inner):
        """`workspace › tab › pane` on the left, the agents' attention on the right.

        When the row is too narrow, parts are given up whole, right to left:
        the counts' words first (the glyph and the number stay), then the
        counts, then the pane, then the tab. A name is never cut to make a
        part fit. When even the workspace alone does not fit, there is no
        line: the frame would cut it, so it is left out, blank line and all.
        """
        place = [self._plain_text(name) for name in self.overview.place]
        attention = self.overview.attention
        if not place and not attention:
            return ""
        # The rungs, widest first: how many names of the place are kept, and
        # how the counts are drawn ("full", "short" or "none").
        if place:
            options = [(len(place), "full"), (len(place), "short"), (len(place), "none")]
            options += [(kept, "none") for kept in range(len(place) - 1, 0, -1)]
        else:
            options = [(0, "full"), (0, "short")]
        # Each rung as the two halves it would draw: the place and the counts.
        rungs = []
        for kept, mode in options:
            counts = "" if mode == "none" else self._attention_text(attention, mode == "full")
            rungs.append((self._context_place(place[:kept]), counts))

        def width(pair):
            parts = [part for part in pair if part]
            return sum(table.visible_width(part) for part in parts) + table.GAP * (
                len(parts) - 1
            )

        # The counts end ROW_INDENT short of the edge, as the indent starts it
        # in from the other edge: a count against the border reads as cut off.
        # A name alone ends the row, so only the leading indent is owed to it.
        indent = table.visible_width(ROW_INDENT)
        room = inner - 2 * indent

        def fits(pair):
            if not pair[1]:
                return indent + table.visible_width(pair[0]) <= inner
            return width(pair) <= room

        fit = next((pair for pair in rungs if fits(pair)), None)
        if fit is None:
            return ""
        left, right = fit
        if not right:
            return ROW_INDENT + left
        pad = room - table.visible_width(left) - table.visible_width(right)
        # With no place there is nothing to separate the counts from.
        spaces = " " * (max(1, pad) if left else pad)
        return ROW_INDENT + left + spaces + right + ROW_INDENT

    def _context_place(self, names):
        """The names of a place, joined with an arrow, in the row's colours."""
        arrow = self._paint(" › ", self.palette.hint)
        return arrow.join(self._paint(name, self.palette.bold) for name in names)

    def _attention_text(self, attention, words):
        """Each category's glyph, count and, when `words`, its word.

        The glyph and the colour are the status ones, so the counts read the
        way the agents list reads its rows. A category with no glyph keeps its
        word, or its count would say nothing. Attention order, two spaces apart.
        """
        cells = []
        for category, count in attention:
            glyph = self.visuals.status_icon(category)
            keep_word = words or not glyph
            text = " ".join(
                part
                for part in (glyph, str(count), category if keep_word else "")
                if part
            )
            cells.append(self._paint(text, self.visuals.status_colour(category)))
        return "  ".join(cells)

    def _chrome_lines(self, hint, inner, items):
        """The chrome of a list of rows, whatever the list is.

        The navigatr has the same chrome as a layer: the same hint line,
        the same filter line and the same messages. Only the hint differs,
        because the navigatr is not a layer.
        """
        lines = []

        if hint:
            # The hint is set in from the edge, like the rows it describes.
            lines.append(
                self._line(ROW_INDENT + hint, self.palette.hint, inner, outside=True)
            )

        if self.filtering or self.filter_query:
            lines.append(self._filter_line(inner))

        if self.message:
            colour = self.palette.ok if self.message_kind == "ok" else self.palette.err
            lines.append(self._line(self.message, colour, inner, outside=True))

        # A key used twice in one layer makes one of the two items
        # unreachable. Say so instead of dropping one in silence.
        duplicates = sorted(set(self._duplicate_keys()))
        if duplicates:
            lines.append(
                self._line(
                    "duplicate key: %s" % ", ".join(repr(key) for key in duplicates),
                    self.palette.err,
                    inner,
                    outside=True,
                )
            )

        if self._query() and not items:
            # A filter that matches nothing says so. An empty box looks
            # like a broken overlay, and the user cannot tell whether the
            # filter or the layer is at fault.
            lines.append(
                self._line(
                    "no match for %s" % self._query(),
                    self.palette.err,
                    inner,
                    outside=True,
                )
            )

        return lines

    def _custom_lines(self, inner, items):
        """What the custom layer has to say for itself.

        The same chrome as every other layer -- the hint, the filter, the
        messages -- plus the things that are true only of this layer: that
        there is nothing to run, that the plugins' actions could not be
        read, what was left out and why, and how many of the entries the
        layer ran out of keys for.
        """
        lines = []
        if self.custom_error:
            lines.append(
                self._line(self.custom_error, self.palette.err, inner, outside=True)
            )
        elif not self.custom_count and not self._query():
            # No commands and no actions: say so plainly, rather than a
            # section that is simply missing.
            lines.append(
                self._line(
                    "no custom commands and no plugin actions", self.palette.err, inner
                )
            )
        if self.custom_skipped:
            lines.append(
                self._line(
                    "%d %s left out: %s"
                    % (
                        len(self.custom_skipped),
                        "entry" if len(self.custom_skipped) == 1 else "entries",
                        "; ".join(self.custom_skipped),
                    ),
                    self.palette.hint,
                    inner,
                    outside=True,
                )
            )
        if self.custom_unkeyed:
            # The pool of keys is finite, and an install with many plugins
            # has more actions than it has characters. Those rows are
            # listed -- the filter finds them -- but no key runs them, so
            # the layer says so rather than leave rows that look runnable.
            lines.append(
                self._line(
                    "%d %s have no key: they cannot be run from here"
                    % (
                        self.custom_unkeyed,
                        "entry" if self.custom_unkeyed == 1 else "entries",
                    ),
                    self.palette.hint,
                    inner,
                )
            )
        return lines

    def _filter_line(self, inner):
        """The line that shows the filter: the query, typed or applied.

        While the query is being typed it is the live part of the overlay,
        so it is drawn in the accent. Once it is applied it is still shown
        -- the user has to be able to see what is hiding rows -- but it is
        not editable until "/" is pressed again.
        """
        prompt, separator, buffer = self._filter_text(inner)
        if self.filtering:
            return "%s%s%s%s%s%s%s" % (
                self.palette.accent,
                prompt,
                self.palette.reset,
                separator,
                self.palette.bold,
                buffer,
                self.palette.reset,
            )
        return "%s%s%s%s%s%s%s" % (
            self.palette.hint,
            prompt,
            self.palette.reset,
            separator,
            self.palette.hint,
            buffer,
            self.palette.reset,
        )

    # -- the filter -----------------------------------------------------------

    def _query(self):
        """The filter in force: the one being typed, or the applied one."""
        return self.filter_draft if self.filtering else self.filter_query

    def _filter_text(self, inner):
        """The filter as it is drawn: the key, the separator and the query.

        The drawn line and the line the cursor is put on both come from
        here, so the cursor is where the typing is.
        """
        room = inner - table.visible_width(FILTER_KEY) - 1
        buffer = truncate(self._query(), max(0, room))
        separator = " " if room > 0 else ""
        return FILTER_KEY, separator, buffer

    def _matches(self, item, query):
        """True when the item's description, its key, its chord or its hint has it."""
        return (
            query in item.desc.lower()
            or query in item.key.lower()
            or query in item.chord.lower()
            or query in item.hint.lower()
        )

    def _groups(self, items):
        """The items split into groups: a heading and the rows under it."""
        groups = []
        heading = None
        group = []
        for item in items:
            if item.heading:
                if heading is not None or group:
                    groups.append((heading, group))
                heading = item
                group = []
                continue
            group.append(item)
        if heading is not None or group:
            groups.append((heading, group))
        return groups

    def _visible_items(self, layer):
        """The rows this layer shows: its items, narrowed by the filter.

        A heading is a marker, not a row: the query never matches it, and it
        is shown only while its group has a row that matches. A heading to
        nowhere is worse than no heading at all.

        A heading is shown once, for its group: the tree emits one heading
        per group, and the loop below adds it once. It is not repeated for
        every row under it.
        """
        query = self._query().lower()
        if not query:
            return list(layer.items)

        kept = []
        for heading, group in self._groups(layer.items):
            matched = [item for item in group if self._matches(item, query)]
            if not matched:
                continue
            if heading is not None:
                kept.append(heading)
            kept.extend(matched)
        return kept

    def _start_filter(self):
        """Open the filter, with the current query so it can be edited."""
        self.filtering = True
        self.filter_draft = self.filter_query
        self.scroll = 0

    def _clear_filter(self):
        """Drop the filter that is in force, and show every row again."""
        self.filtering = False
        self.filter_draft = ""
        self.filter_query = ""
        self.scroll = 0

    def _handle_filter(self, key):
        """The keys that mean something while a filter is being typed.

        A printable character is part of the query, not a command: `p`, `v`
        and `x` are actions in the layers, and while the filter is open
        they are only letters.

        The scroll keys still scroll. A filter that matches thirty rows is
        still thirty rows, and the user has to be able to reach the last
        one without accepting the filter first.
        """
        if key.name == "esc":
            # Escape clears the filter and shows everything again. It does
            # not go up a level: the filter is what it opened.
            self._clear_filter()
            return
        if key.name == "enter":
            # The filter stays in force, so the user can see what it hides.
            self.filter_query = self.filter_draft
            self.filtering = False
            self.scroll = 0
            self._cursor_to_the_first_match()
            return
        if key.name == "backspace":
            self.filter_draft = self.filter_draft[:-1]
            self.scroll = 0
            return
        # The scroll keys, before the query: they move the window over the
        # rows the query matches.
        if self._scroll_by_key(key):
            return
        if key.name == "char" and key.char.isprintable():
            self.filter_draft += key.char
            self.scroll = 0

    # -- the window -----------------------------------------------------------

    def _budget(self, rows, chrome_rows, frame):
        """How many item rows fit on the screen.

        The rows are counted from what the render actually writes: the
        frame's two borders -- or the plain footer when there is no frame
        -- the lines around the rows, the row the cursor ends up on, and
        the detail region under the list.

        That last row is the one that used to be missing. Every line the
        overlay writes ends with a newline, so the last newline leaves the
        cursor on the row *after* the last line, and a frame that filled
        the screen exactly scrolled by one: the top border, and the
        breadcrumb in it, went off the top of the screen.
        """
        used = chrome_rows + (FRAME_ROWS if frame else PLAIN_ROWS)
        used += self._detail_rows(rows)
        return max(0, rows - used)

    def _window(self, items, budget):
        """The slice of the items on screen, with the scroll clamped to it."""
        limit = max(0, len(items) - budget)
        start = max(0, min(self.scroll, limit))
        self.scroll = start
        return start, start + budget

    def _window_state(self):
        """(lines, budget) for the layer as it is right now.

        The budget is the same one the render uses. It has to be: the
        scroll is clamped to it, and a clamp that is k rows too small --
        because the custom layer's own lines were left out of the count --
        makes the last k rows unreachable, and the position badge claims
        a row that can never be shown.
        """
        if self.navigatr is not None:
            items = self._navigatr_visible()
            rows, inner, frame = self._layout()
            chrome = self._navigatr_chrome(inner, items)
            return items, self._budget(rows, len(chrome), frame)
        layer = self.tree.layer(self.layer_id)
        rows, inner, frame = self._layout()
        if layer is None:
            return [], 1
        items = self._visible_items(layer)
        chrome = self._layer_chrome(layer, inner, items)
        body = self._layer_rows(layer, inner, items)
        return body, self._budget(rows, len(chrome), frame)

    def _scroll(self, delta):
        """Move the window by `delta` rows, and stop at either end."""
        items, budget = self._window_state()
        limit = max(0, len(items) - budget)
        start = max(0, min(self.scroll, limit))
        self.scroll = max(0, min(start + delta, limit))

    def _scroll_by_key(self, key):
        """Scroll for a scroll key. True when the key was one of them.

        The same keys scroll in browsing mode and while the filter is
        open: the arrows were ignored before the scroll existed, so they
        are free. The table is SCROLL_KEYS.

        In the navigatr the same keys move the cursor instead of the
        window: there the cursor is the position, and the window follows
        it. The keys are the same; only the mover differs.
        """
        move = self._move_cursor if self.navigatr is not None else self._scroll
        name = key.name
        if key.name == "char" and key.char == CTRL_U:
            name = "ctrl-u"
        if name not in SCROLL_KEYS:
            return False
        sign, page = SCROLL_KEYS[name]
        move(sign * (self._page() if page else 1))
        return True

    def _page(self):
        """How far a page key moves: half the visible rows, at least one."""
        _items, budget = self._window_state()
        return max(1, budget // 2)

    # -- the frame -----------------------------------------------------------

    def _top_border(self, inner):
        """The top border, with the breadcrumb in it.

        The right-hand end of the border carries what the list holds: how
        many spaces and panes, or how many agents and how many of them
        are blocked. It is the cheapest thing in the window to be useful,
        and it is where Herdr's own navigation surface puts its count.
        """
        summary = self.navigatr.summary if self.navigatr is not None else ""
        return self._border(
            FRAME_TOP_LEFT, FRAME_TOP_RIGHT, self._breadcrumb(), inner, summary
        )

    def _bottom_border(self, inner):
        """The bottom border, with the key hints and the position in it."""
        # The border keeps four columns for itself: the left corner, the right
        # corner and the rule beside each. The badge takes some of what is
        # left, so the hints are told what they will really get - otherwise
        # they are cut after the fact and end in an ellipsis.
        room = inner - 4
        _, badge_width, spacer = self._badge_layout(self._position(), room)
        return self._border(
            FRAME_BOTTOM_LEFT,
            FRAME_BOTTOM_RIGHT,
            self._footer_text(room - badge_width - spacer),
            inner,
            self._position(),
        )

    def _position(self):
        """Where we are in the list, e.g. "12/44", or "" when it all fits.

        The indicator only appears when the layer is longer than the window.
        A "44/44" on a list that fits says nothing, and a position that is
        not there is worse than no position at all.
        """
        if not self._view_total or self._view_total <= self._view_budget:
            return ""
        # In the navigatr the cursor is the position, and the window is only
        # where it happens to be drawn. In a layer it is the first row shown.
        if self.navigatr is not None:
            current = self.navigatr.cursor + 1
        else:
            current = self._view_first
        return "%d/%d" % (current, self._view_total)

    def _badge_layout(self, badge, room):
        """The badge, how wide it is, and the space before it.

        The badge and the key hints share one room in the border, so whoever
        writes the hints has to know how much the badge will take. Asking the
        border afterwards means the hints are cut after the fact, and a hint
        that ends in "..." is worse than one that was never there.
        """
        badge_shown = ""
        if badge:
            candidate = truncate(badge, max(0, room - 3))
            # The badge needs a column of text and a column of rule beside
            # it, or the border would be wider than the screen.
            if table.visible_width(candidate) + 3 <= room:
                badge_shown = candidate
        badge_width = table.visible_width(badge_shown)
        # The space between the hints and the badge.
        spacer = 1 if badge_shown else 0
        return badge_shown, badge_width, spacer

    def _border(self, left, right, text, inner, badge=""):
        """A top or bottom border with `text` in it.

        The corners and the left edge are the accent -- that edge is the bar
        that says which layer you are in -- and the rule itself is muted, so
        the frame does not shout over the content.

        The text is truncated rather than allowed to push the border out: the
        right border has to be at the same column on every line. The badge
        (where we are in the list) sits next to the right border, so it
        survives when the hints have to be shortened -- and it is dropped
        altogether rather than push the border past the edge of the screen.
        """
        room = inner - 4
        badge_shown, badge_width, spacer = self._badge_layout(badge, room)
        shown = truncate(text, max(1, room - badge_width - spacer))
        accent = self.palette.accent
        hint = self.palette.hint
        reset = self.palette.reset
        # With no text the rule runs straight from the corner to the badge. A
        # gap around nothing ("╭─  ─") reads as a missing word.
        lead = [hint, FRAME_HORIZONTAL, reset, " ", shown, " "] if shown else []
        lead_width = table.visible_width(shown) + 3 if shown else 0
        fill = max(1, inner - lead_width - badge_width - spacer)
        return "".join(
            [
                accent, left, reset,
                *lead,
                hint, badge_shown, " " if badge_shown else "",
                hint, FRAME_HORIZONTAL * fill, reset,
                hint, right, reset,
            ]
        )

    def _frame_row(self, line, inner, frame):
        """One line of the body, between the two borders."""
        if not frame:
            return line
        return "%s%s%s%s%s%s%s" % (
            self.palette.accent,
            FRAME_VERTICAL,
            self.palette.reset,
            self._fit(line, inner),
            self.palette.hint,
            FRAME_VERTICAL,
            self.palette.reset,
        )

    def _fit(self, line, inner):
        """Pad `line` to `inner` columns, so the right border lines up.

        Only padding. A line that is too wide is left too wide: the frame
        must not hide it, because that is what the anti-wrap guard is for.
        """
        width = table.visible_width(line)
        if width < inner:
            return line + " " * (inner - width)
        return line

    def _breadcrumb(self):
        """The path below the root: "panes", or "custom › panes".

        The root has no crumb. Herdr's popup frame already says "Managr", so
        saying it again in our border is noise, and the root's border is a
        plain rule. The last crumb is the layer you are in, and it is the one
        that is coloured: it answers "where am I?" at a glance.
        """
        parts = []
        if self.navigatr is not None:
            parts.append(AGENTS_TITLE if self._is_agents() else tree_mod.NAVIGATR_TITLE)
        else:
            for layer_id in self.stack:
                layer = self.tree.layer(layer_id)
                if layer is not None:
                    parts.append(layer.title)
        if not parts:
            return ""
        last = "%s%s%s%s" % (
            self.palette.accent,
            self.palette.bold,
            parts[-1],
            self.palette.reset,
        )
        return " › ".join(parts[:-1] + [last])

    def _footer_text(self, width=None):
        """The key hints: what the keys do, on the screen they are drawn on.

        The footer is the only place the user reads what a key does, so it
        names a key only where that key works. The reference view's key
        works on the root, and not while the filter is being typed: there
        "?" is a letter of the query. The TUI keys are in the root's tools
        section, so the footer does not repeat them.

        The hint says what Escape does *now*: while a filter is in force it
        clears the filter, and only a second Escape goes up a level. The
        footer is a ladder: the first option that fits the width is the one
        shown, so a hint is never cut in half.
        """
        if self.navigatr is not None:
            return self._navigatr_footer(width)
        if self.input_prompt is not None:
            # A value is being typed: Enter confirms and Escape cancels, and
            # the other keys are letters of the value.
            return _first_that_fits([["enter confirm", "esc cancel"]], width)
        reference = ""
        if self.layer_id == "root" and self.tree.reference_key and not self.filtering:
            reference = "%s all bindings" % self.tree.reference_key
        # "/filter" is named only where "/" starts the filter. A layer that
        # binds the key keeps it, and so does a reference key of "/".
        filter_hint = "" if self._filter_key_is_taken() else "/filter"
        if self.filtering:
            # The query is being typed: Escape throws it away, Enter keeps it.
            options = [["esc clear", "enter keep"], ["esc clear"]]
        elif self.layer_id == "root":
            # Backspace at the root closes the overlay, so it is not named.
            if self.filter_query:
                options = [["esc clear filter", reference], ["esc clear filter"]]
            else:
                options = [
                    ["esc close", reference, filter_hint],
                    ["esc close", reference],
                    ["esc close"],
                ]
        elif self.filter_query:
            options = [["esc clear filter", "⌫ up"], ["esc clear filter"]]
        else:
            # Escape goes up one level here, the same as backspace does.
            options = [["esc back", "⌫ up", filter_hint], ["esc back", "⌫ up"], ["esc back"]]
        return _first_that_fits(options, width)

    def _filter_key_is_taken(self):
        """True when "/" does something other than start the filter here.

        The root's reference view is looked at before any item, so its key
        wins; a layer's items are looked at before the filter, so a layer
        that binds "/" keeps it. The footer must not name a filter that the
        key does not start.
        """
        if self.layer_id == "root" and self.tree.reference_key == FILTER_KEY:
            return True
        return FILTER_KEY in self._key_lookup()[0]

    def _navigatr_footer(self, width=None):
        """The key hints of the navigatr.

        The navigatr has no layer actions, so `j` and `k` are free to move
        the cursor -- and the user expects them to, because they move the
        cursor everywhere else. The footer says so, because the footer is
        the only place the user can read what the keys do.

        Escape goes back to the root layer, and it does not close the
        overlay: the navigatr is a mode, not the end of the road. It
        clears the filter first, when there is one.

        **The footer is one line and it does not have room for everything.**
        The room is the popup's own width, and the position badge takes
        some of it. So the hints are a ladder, widest first, and the first
        one that fits is the one that is shown: a hint that gets cut in
        half says less than one that is complete.

        The keys that cannot be guessed come first in the ladder, because
        they are the ones nobody finds any other way: `space` folds a row,
        `x` folds them all, `r` starts the rearranging and `←`/`→` walk the
        tree.
        The numbers and the movement keys have been in the footer since
        the beginning and the user knows them.
        """
        noun = "agent" if self._is_agents() else "space"
        if self.filtering:
            # The query is being typed: Escape throws it away, Enter keeps
            # it.
            return "esc clear · enter keep · ↑↓ j/k move"
        if self.filter_query:
            # A filter is in force: Escape clears it and the navigatr
            # stays. The hint has to say which of the two Escape does.
            # The rows are still numbered and a digit still jumps, so the
            # numbers are mentioned here too when they fit.
            base = "esc clear filter · enter jump · ↑↓ j/k move"
            with_numbers = "esc clear filter · 1-9 %s · enter jump · ↑↓ j/k move" % noun
            if width is None or table.visible_width(with_numbers) <= width:
                return with_numbers
            return base
        if self._rearranging:
            return self._rearrange_footer(width)
        if self._is_agents():
            # The agents list is a flat list of agents. There are no spaces
            # in it to fold and nothing in it to rearrange, so the footer
            # does not offer the keys that do those things.
            for text in (
                "esc back · 1-9 agent · enter jump · ↑↓ j/k move · /filter",
                "esc back · enter jump · ↑↓ j/k move · /filter",
                "esc back · enter jump · ↑↓ j/k move",
                "esc back",
            ):
                if width is None or table.visible_width(text) <= width:
                    return text
            return "esc back"
        for text in (
            "esc back · 1-9 space · space fold · x all · ←→ walk · r move · enter jump · ↑↓ j/k move",
            "esc back · space fold · x all · ←→ walk · r move · enter jump · ↑↓ j/k move",
            "esc back · space fold · x all · ←→ walk · r move · enter jump",
            "esc back · space fold · x all · r move · ←→ walk",
            "esc back · space fold · x all · r move",
            "esc back · space fold · x all",
            "esc back",
        ):
            if width is None or table.visible_width(text) <= width:
                return text
        return "esc back"

    def _rearrange_footer(self, width=None):
        """The key hints while the rearranging is on.

        The footer says what enter does NOW: it picks the row up when
        nothing is carried, and puts the carried row down when something
        is. A hint that says one of the two when the key does the other
        is a hint that lies.
        """
        if self._carried is None:
            base = "esc cancel · enter pick up · ↑↓ j/k move"
            if width is None or table.visible_width(base) <= width:
                return base
            return "esc cancel · enter pick up"
        if self._carried["kind"] == navigatr_mod.PANE:
            wide = "esc cancel · enter drop · d split %s · ↑↓ j/k move" % self._split
            base = "esc cancel · enter drop · ↑↓ j/k move"
        else:
            wide = "esc cancel · enter drop · ↑↓ j/k move"
            base = "esc cancel · enter drop"
        if width is None or table.visible_width(wide) <= width:
            return wide
        return base

    def _plain_footer(self, inner):
        """The key hints as a line of their own, for the frameless layout."""
        position = self._position()
        # The position is appended after the hints, so it comes off the room
        # they are given.
        taken = table.visible_width(position) + (3 if position else 0)
        text = self._footer_text(inner - len(ROW_INDENT) - taken)
        if position:
            text = "%s · %s" % (text, position)
        return self._line(ROW_INDENT + text, self.palette.hint, inner)

    def _input_line(self, width):
        """The prompt and the buffer, budgeted against one width.

        The two are halves of one line, so they share one budget. Truncated
        separately they give a line up to 2*width+1 columns wide, which
        wraps the cursor and lands the next line in the middle of a row.
        A long branch name in `rename_pane` or `new_worktree` reaches it.

        The prompt gets at most half the line: it is a fixed label, and the
        buffer is what the user is typing.

        Returns (prompt, separator, buffer), in the order they are drawn.
        """
        prompt = truncate(self.input_prompt, max(1, width // 2))
        room = width - table.visible_width(prompt) - 1
        buffer = truncate(self.input_buffer, max(0, room))
        return prompt, " " if room > 0 else "", buffer

    def _item_row(self, item):
        """The cells of one item row: key, icon, description, chord and note."""
        if item.heading:
            return self._heading_row(item)
        if item.key:
            colour = self.palette.hint if item.is_hint else self.palette.accent
            key = "%s%s%s" % (colour, item.key, self.palette.reset)
        else:
            key = ""
        icon = ""
        if item.is_layer or item.is_mode:
            # One glyph per layer, on the entry that enters it -- and one
            # for the navigatr, which the root lists as well.
            icon = self.visuals.layer_icon(item.action.split(":", 1)[1])
        elif item.action in (actions_mod.RUN_TUI, actions_mod.RUN_TUI_SPLIT):
            # Every root row takes a glyph: an entry with none would leave
            # its icon cell blank. The split of a program has its glyph.
            entry = self.tree.tui_at(item.value)
            icon = self.visuals.tui_icon(entry.icon) if entry else ""
        chord = (
            "%s%s%s" % (self.palette.chord, item.chord, self.palette.reset)
            if item.chord
            else ""
        )
        note = ""
        if item.note:
            # The row has something to say about itself: the custom layer's
            # window commands have to be pressed in Herdr, because the
            # overlay is a popup and cannot open another one.
            note = "%s%s%s" % (self.palette.hint, item.note, self.palette.reset)
        elif item.is_hint and item.chord:
            # An action Herdr owns: the chord has to be pressed in Herdr
            # itself. The note is a column of its own, so it cannot push the
            # chords out of line.
            note = "%spress this in herdr%s" % (self.palette.hint, self.palette.reset)
        return [key, icon, item.desc, chord, note]

    def _heading_row(self, item):
        """The row that heads a group in the reference view.

        The tree marker says "a group starts here", and the group's own
        glyph says which one. Both come from the herdr-navigator plugin, so
        the two read as one family.
        """
        glyph = self.visuals.group_icon(item.heading)
        desc = "%s %s" % (glyph, item.desc) if glyph else item.desc
        styled = "%s%s%s%s" % (
            self.palette.accent,
            self.palette.bold,
            desc,
            self.palette.reset,
        )
        return [self.visuals.marker("branch"), "", styled, "", ""]

    # -- input --------------------------------------------------------------

    def _key_lookup(self):
        """Map key -> item for the current layer, plus any duplicated keys.

        Two items in one layer with the same key are a configuration mistake:
        one of them silently shadows the other. We keep the first and report
        the clash rather than dropping one of them in silence.
        """
        layer = self.tree.layer(self.layer_id)
        lookup = {}
        duplicates = []
        for item in layer.items:
            if not item.key:
                continue
            if item.key in lookup:
                duplicates.append(item.key)
                continue
            lookup[item.key] = item
        return lookup, duplicates

    def _duplicate_keys(self):
        return self._key_lookup()[1]

    def handle(self, key):
        if key.name == "eof":
            self.running = False
            return
        if key.name == "ctrl-c":
            self.running = False
            return

        if self.input_prompt is not None:
            self._handle_input(key)
            return

        if self.filtering:
            # While the filter is open it owns the keys: a letter is part of
            # the query, not a command.
            self._handle_filter(key)
            return

        if self.navigatr is not None:
            # The navigatr owns the keys while it is open: there are no
            # layer actions in it, so the keys are its own.
            self._handle_navigatr(key)
            return

        if key.name == "esc":
            # A filter that is in force is the last thing the user asked
            # for, so Escape undoes it before it undoes anything else: the
            # list goes back to every row, and only a second Escape goes
            # up a level.
            if self.filter_query:
                self._clear_filter()
                return
            self._up()
            return
        if key.name == "backspace":
            self._up()
            return

        # The scroll keys. The arrows were ignored before, so they are free;
        # `j` and `k` are not, because they are actions in the panes and
        # navigation layers.
        if self._scroll_by_key(key):
            return

        if key.name in ("left", "right", "tab", "enter"):
            return

        if key.name != "char":
            return

        pressed = key.char

        # The reference view. The key is the one the tree was built with
        # (layers.toml's `reference_key`), not a constant here, and it is
        # empty when the root does not list the reference view: a layer that
        # took the key keeps it.
        if self.layer_id == "root" and self.tree.reference_key and pressed == self.tree.reference_key:
            self._enter("reference")
            return

        lookup, duplicates = self._key_lookup()
        if pressed in duplicates:
            self.message = "duplicate key %r in this layer" % pressed
            self.message_kind = "err"
            return

        item = lookup.get(pressed)
        if item is None:
            if pressed == FILTER_KEY:
                # The filter. A layer that binds "/" itself keeps it: the
                # filter only takes the key when nothing else wants it.
                self._start_filter()
                return
            self.message = "no binding for %r" % pressed
            self.message_kind = "err"
            return

        if item.action.startswith("layer:"):
            self._enter(item.action.split(":", 1)[1])
            return

        if item.action == tree_mod.NAVIGATR_ACTION:
            # The navigatr. It is listed in the root, so the key is
            # discoverable, and a layer that binds the key itself keeps it
            # -- exactly like the filter key: the key is only taken when
            # nothing else wants it.
            self._open_navigatr()
            return

        if item.action == tree_mod.AGENTS_ACTION:
            # The agents list. The same mode with a different list: the
            # same keys, the same footer, and the agents of the session
            # the ones that want attention first.
            self._open_navigatr(navigatr_mod.AGENTS)
            return

        if not item.executable:
            self.message = "%s has no socket method -- press %s in herdr" % (
                item.desc,
                item.chord or "the chord",
            )
            self.message_kind = "err"
            return

        prompt = item.prompt
        if prompt and not item.value:
            self.input_prompt = prompt
            self.input_buffer = ""
            self.input_item = item
            return

        if item.action in (flags_mod.TOOL_FLAG, flags_mod.HERDR_FLAG):
            # A flag is toggled in place: the overlay stays open and the
            # row shows the new state at once.
            self._toggle(item)
            return

        # The custom layer's rows are not keymap actions: the overlay says
        # which entry the key stands for, and the action map runs it.
        if item.action in (actions_mod.RUN_TUI, actions_mod.RUN_TUI_SPLIT):
            self.context.entry = self.tree.tui_at(item.value)
        else:
            self.context.entry = self._custom_entry(item)
        self._run(item, item.value or None)

    def _custom_entry(self, item):
        """The custom entry a key stands for, or None.

        The custom layer's rows are built when the layer is opened, so the
        overlay keeps them: the action map has to know which plugin action
        to invoke, and which command to run.
        """
        if self.layer_id != custom_mod.LAYER_ID:
            return None
        return self.custom_entries.get(item.key)

    # -- the navigatr --------------------------------------------------------

    def _open_navigatr(self, kind=navigatr_mod.PLACES):
        """Open the navigatr, with the live session in it.

        The data is fetched here, not on every render: a render happens on
        every keystroke, and a socket round trip per keystroke would make
        the overlay feel like it is lagging. Re-entering the navigatr
        fetches it again, so the tree is never staler than the last visit.
        """
        self.navigatr = navigatr_mod.fetch(self.context.client, kind=kind)
        # The filter belongs to the layer it was typed in, and so does the
        # scroll: a fresh navigatr starts at the top with nothing hidden.
        self._reset_view()
        if kind == navigatr_mod.PLACES:
            # The cursor starts where the session is: the current pane.
            here = self._here(self._navigatr_visible())
            if here >= 0:
                self.navigatr.cursor = here

    def _close_navigatr(self):
        """Leave the navigatr and go back to the root layer.

        The overlay stays open: the navigatr is a mode, not the end of the
        road.
        """
        self.navigatr = None
        self.layer_id = "root"
        self.stack = []
        self._stop_rearranging()
        self._reset_view()
        self._read_root()

    def _handle_navigatr(self, key):
        """The keys the navigatr owns.

        There are no layer actions in it, so `j` and `k` are free -- and
        the user expects them to move the cursor, because they move it
        everywhere else. The arrows move it too, and so do the page keys.

        Escape undoes the filter before it undoes anything else, exactly
        as it does in a layer: a filter in force is the last thing the
        user asked for, so it goes first and the navigatr stays.

        `space` folds or opens the row under the cursor (the space or tab a
        pane is in); `x` folds every space, or opens them all when none is
        open. `←`/`h` folds what the row is in (the cursor goes to it), and
        `→`/`l` opens a folded row (the cursor goes to its first pane). `r`
        starts the rearranging, where a tab or a pane is picked up and put
        down somewhere else.
        """
        if key.name == "esc":
            if self.filter_query:
                self._clear_filter()
                return
            if self._rearranging:
                self._stop_rearranging()
                return
            self._close_navigatr()
            return
        if key.name == "backspace":
            if self._rearranging:
                self._stop_rearranging()
                return
            self._close_navigatr()
            return
        if key.name == "enter":
            if self._rearranging:
                self._rearrange_enter()
                return
            self._jump()
            return
        if key.name == "char":
            if key.char == FILTER_KEY:
                if self._rearranging:
                    # A filter would take the row that is being carried
                    # out of the list, and there would be nowhere to put
                    # it down.
                    self.message = "esc leaves the rearranging first"
                    self.message_kind = "err"
                    return
                # The filter. The navigatr has no actions of its own, so
                # "/" is always free here.
                self._start_filter()
                return
            if key.char == "j":
                self._move_cursor(1)
                return
            if key.char == "k":
                self._move_cursor(-1)
                return
            if key.char in "123456789":
                # A number moves the cursor to that row: a space in the
                # places tree, an agent in the agents list. `enter` is what
                # selects it, the same as it is for every other row.
                self._move_to_number(key.char)
                return
            if self._rearranging:
                self._rearrange_char(key.char)
                return
            if key.char in FOLD_KEYS:
                self._fold_key(FOLD_KEYS[key.char])
                return
            if key.char == "r":
                self._start_rearranging()
                return
            self.message = "no binding for %r" % key.char
            self.message_kind = "err"
            return
        if key.name in ("left", "right") and not self._rearranging:
            self._fold_key(key.name)
            return
        # The scroll keys: up, down, the page keys and ctrl+d / ctrl+u.
        self._scroll_by_key(key)

    # -- the folds ------------------------------------------------------------

    def _fold_key(self, action):
        """Fold, open or walk the tree: `toggle`, `all`, `left` or `right`."""
        if self._is_agents():
            if action in ("left", "right"):
                return
            self.message = "there are no spaces to fold here"
            self.message_kind = "err"
            return
        rows = self._navigatr_visible()
        if not rows:
            return
        index = self.navigatr.cursor
        row = rows[index]
        key = self._fold_key_of(row)
        folded = key is not None and key in self._folded
        if action == "right" and not folded:
            # Only a folded row has anything to open.
            return
        if self._query():
            # A filter suspends the folds: a fold would change nothing the
            # user can see.
            self.message = "the filter is showing everything"
            self.message_kind = "err"
            return
        if action == "all":
            spaces = [
                self._fold_key_of(r)
                for r in rows
                if r.kind == navigatr_mod.WORKSPACE and self._fold_key_of(r)
            ]
            if any(space not in self._folded for space in spaces):
                self._set_folds({space: True for space in spaces})
                return
            # Opening them all opens the tabs in them too: "everything".
            changes = {space: False for space in spaces}
            changes.update(
                {
                    (r.kind, r.params.get("tab_id", "")): False
                    for r in self.navigatr.rows
                    if r.kind == navigatr_mod.TAB
                }
            )
            self._set_folds(changes)
            return
        if key is None or (action == "left" and folded):
            # A pane (or a row already folded): `space` and left fold what
            # it is in, and the cursor goes to that row.
            parent = self._navigatr_parent(rows, index)
            if parent < 0 and action == "left":
                return
            if parent < 0:
                self.message = "there is nothing here to fold"
                self.message_kind = "err"
                return
            key = self._fold_key_of(rows[parent])
            folded = False
        if action == "toggle":
            self._set_folds({key: not folded})
        else:
            self._set_folds({key: action == "left"})

    def _set_folds(self, changes):
        """Fold or open rows, and keep the cursor where it was.

        The cursor is a place in the list of visible rows, and folding takes
        rows out of it -- so the cursor goes back to the row it was on, or,
        when that row was folded away, to the nearest row above it that is
        still drawn: the space or the tab that hid it.
        """
        rows = self._navigatr_visible()
        before = rows[: self.navigatr.cursor + 1]
        self._folds.update(changes)
        after = self._folded_rows(self.navigatr.rows)
        for row in reversed(before):
            for index, candidate in enumerate(after):
                if candidate is row:
                    self.navigatr.cursor = index
                    return
        self.navigatr.cursor = 0

    # -- the rearranging -----------------------------------------------------

    def _start_rearranging(self):
        """Start the rearranging: the mode where enter picks up and drops."""
        if self._is_agents():
            self.message = "there is nothing to rearrange in the agents list"
            self.message_kind = "err"
            return
        if self._query():
            # The filter hides rows, and a row that is hidden cannot be
            # picked up: esc clears it.
            self.message = "clear the filter (esc) to rearrange"
            self.message_kind = "err"
            return
        row = self._cursor_row()
        self._rearranging = True
        self._carried = None
        self._put_cursor_on(row)
        self.message = "enter picks it up, enter puts it down"
        self.message_kind = "ok"

    def _stop_rearranging(self):
        """Leave the rearranging, and put down whatever was carried."""
        row = self._cursor_row()
        self._rearranging = False
        self._carried = None
        self._put_cursor_on(row)
        self.message = ""

    def _cursor_row(self):
        """The row under the cursor, or None."""
        if self.navigatr is None:
            return None
        rows = self._navigatr_visible()
        return rows[self.navigatr.cursor] if rows else None

    def _put_cursor_on(self, row):
        """Keep the cursor on `row` when the rows drawn change around it.

        The rearranging draws the tabs the tree hides, so an index would
        point at another row. A row no longer drawn (a hidden tab) leaves
        the cursor on the row after it: its pane.
        """
        if row is None or self.navigatr is None:
            return
        rows = self._folded_rows(self.navigatr.rows)
        everything = self.navigatr.rows
        position = next((i for i, r in enumerate(everything) if r is row), None)
        if position is None:
            return
        for candidate in everything[position:]:
            for index, drawn in enumerate(rows):
                if drawn is candidate:
                    self.navigatr.cursor = index
                    return

    def _rearrange_char(self, pressed):
        """The keys the rearranging owns on top of the navigatr's."""
        if pressed == "d":
            if self._carried is None or self._carried["kind"] != navigatr_mod.PANE:
                self.message = "a split is only asked for when a pane is carried"
                self.message_kind = "err"
                return
            self._split = "down" if self._split == "right" else "right"
            self.message = "split %s" % self._split
            self.message_kind = "ok"
            return
        if pressed == "r" or pressed in FOLD_KEYS:
            # A fold would take the row being carried out of the list, and
            # there would be nowhere to put it down.
            self.message = "esc leaves the rearranging first"
            self.message_kind = "err"
            return
        self.message = "no binding for %r" % pressed
        self.message_kind = "err"

    def _rearrange_enter(self):
        """Pick the row under the cursor up, or put the carried one down."""
        rows = self._navigatr_visible()
        if not rows:
            self.message = "there is nothing to rearrange"
            self.message_kind = "err"
            return
        index = self.navigatr.cursor
        if not 0 <= index < len(rows):
            return
        row = rows[index]
        if self._carried is None:
            self._pick_up(row)
            return
        self._drop(row)

    def _pick_up(self, row):
        """Take the row with the cursor: a tab or a pane."""
        if row.kind in (navigatr_mod.TAB, navigatr_mod.PANE):
            self._carried = {"kind": row.kind, "row": row}
            noun = "tab" if row.kind == navigatr_mod.TAB else "pane"
            self.message = "carrying the %s %s" % (noun, row.label)
            self.message_kind = "ok"
            return
        self.message = "a space is not something you can move"
        self.message_kind = "err"

    def _drop(self, target):
        """Put the carried row down on the target row."""
        carried = self._carried
        if carried is None:
            return
        client = self.context.client
        if carried["kind"] == navigatr_mod.TAB:
            ok, message = navigatr_mod.move_tab(
                client, carried["row"], target, self.navigatr.rows
            )
        else:
            ok, message = navigatr_mod.move_pane(
                client, carried["row"], target, self._split
            )
        if not ok:
            # The row is still carried: the user can aim somewhere else
            # instead of starting over.
            self.message = message
            self.message_kind = "err"
            return
        self._carried = None
        self._rearranging = False
        self.message = message
        self.message_kind = "ok"
        # The tree is a picture of the session, and the session has just
        # changed: it is fetched again, or the navigatr shows a place that
        # is not there any more.
        kind = self.navigatr.kind
        self.navigatr = navigatr_mod.fetch(client, kind=kind)
        self._reset_view()
        # The context is a snapshot, and a pane that moved is not in the
        # place it was. The overlay closes if the space or the tab it was
        # opened in is gone -- the same rule every other action follows.
        if self._left_the_context():
            self.running = False

    def _jump(self):
        """Go to the row under the cursor, and close the overlay.

        A target that has gone away -- a pane closed while the navigatr
        was open -- is reported and the overlay stays open, because the
        useful next move is another key.
        """
        rows = self._navigatr_visible()
        if not rows:
            self.message = "there is nothing to go to"
            self.message_kind = "err"
            return
        self._jump_to_row(rows, self.navigatr.cursor)

    def _move_to_number(self, digit):
        """Move the cursor to the row carrying that number.

        The number does NOT jump. It moves the cursor, so the user can see
        where they are pointing before committing, and `enter` does what
        enter has always done: it goes to the row under the cursor. With
        several rows to choose from, aiming with a number and confirming
        with enter is faster than hunting with the arrow keys, and it
        cannot land on the wrong one.
        """
        rows = self._navigatr_visible()
        numbers = self._navigatr_numbers(rows)
        for index, number in numbers.items():
            if number == digit:
                self.navigatr.cursor = index
                return
        noun = "agent" if self._is_agents() else "space"
        self.message = "no %s numbered %s" % (noun, digit)
        self.message_kind = "err"

    def _jump_to_row(self, rows, index):
        """Jump to one row of the tree, and close the overlay."""
        if index < 0 or index >= len(rows):
            self.message = "there is nothing to go to"
            self.message_kind = "err"
            return
        # The cursor goes where the jump went, so the overlay and the session
        # agree if it is still open.
        self.navigatr.cursor = index
        ok, message = navigatr_mod.jump(self.context.client, rows[index])
        if not ok:
            self.message = message
            self.message_kind = "err"
            return
        self.running = False

    def _end_input(self):
        """Leave the input state: the prompt, what was typed and the item."""
        self.input_prompt = None
        self.input_buffer = ""
        self.input_item = None

    def _handle_input(self, key):
        if key.name == "esc":
            self._end_input()
            self.message = "cancelled"
            self.message_kind = "ok"
            return
        if key.name == "enter":
            item = self.input_item
            value = self.input_buffer
            self._end_input()
            if item is not None:
                self._run(item, value)
            return
        if key.name == "backspace":
            self.input_buffer = self.input_buffer[:-1]
            return
        if key.name == "char":
            self.input_buffer += key.char

    def _run(self, item, value):
        executor = actions_mod.EXECUTORS.get(item.action)
        if executor is None:
            self.message = "%s is not executable" % item.action
            self.message_kind = "err"
            return
        try:
            outcome = executor(self.context, value)
        except Exception as exc:  # noqa: BLE001 - an overlay must not die
            self.message = failure(exc, "%s failed" % item.action)
            self.message_kind = "err"
            return

        if outcome.handover is not None:
            # The overlay is about to become the program. Nothing after
            # this is the overlay's business: the context is not re-read
            # and no message is drawn, because there is no next frame.
            self._handover = outcome.handover
            self.running = False
            return
        self.message = outcome.message or item.desc
        # A refusal is not a success: the overlay colours the message to
        # say which one it was.
        self.message_kind = outcome.kind or "ok"
        # The session can move under the overlay. The context is a
        # snapshot of where it was opened, and every action that names a
        # pane, a tab or a space names it from that snapshot -- so the
        # context is re-read after every action, and the overlay closes
        # itself when the workspace or the tab it was opened in is no
        # longer the current one.
        if self._left_the_context():
            self.running = False
            return
        # `keep = true` in the tree keeps the overlay open for repeatable
        # verbs (move focus, resize). Without it the nav layer closes on the
        # first move and the user cannot move twice.
        if outcome.close or not (outcome.keep_open or item.keep):
            self.running = False
            return
        if self.layer_id == "root":
            # The action left the overlay open on the root, so the root is
            # shown again and its read is taken again.
            self._read_root()

    def _key_waiting(self, fd):
        """True when a key arrives within IDLE_CHECK_SECONDS.

        Without `select` (or when it fails) the read just blocks, as it
        did before the idle check.
        """
        if select is None:
            return True
        try:
            ready, _, _ = select.select([fd], [], [], IDLE_CHECK_SECONDS)
        except (OSError, ValueError):
            return True
        return bool(ready)

    def _check_while_idle(self):
        """Close the overlay when the workspace or tab moved while it sat idle.

        A popup is a session singleton and holds the keyboard where it was
        opened, so the overlay closes when the session leaves its place --
        and the session can leave without a key pressed here: a click on
        another workspace. The check after an action does not see that, so
        the place is read again whenever the overlay sits idle.

        A context that could not be named at open is adopted, not compared,
        as the root's read does.
        """
        if self.context.workspace_id is None or self.context.tab_id is None:
            self.context.refresh()
            return
        if self._left_the_context():
            self.running = False

    def _left_the_context(self):
        """True when the action moved the workspace or the tab.

        A popup is a session-modal resource: it takes every keystroke
        wherever it was opened. So an action that switches the workspace
        and leaves the overlay open strands the popup on the old one --
        the user is in the new workspace and the keyboard is still in the
        old, and the plugin cannot be opened again until the overlay is
        closed by hand.

        The same is true of the tab: the overlay's context names the tab
        it was opened in, and an action that switches tabs leaves every
        later action pointing at the old one.

        So the context is re-read after every action, and the overlay
        closes when the workspace or the tab changed. The pane is not part
        of this: moving the focus between panes is the whole point of the
        navigation layer, and the overlay stays open for it.
        """
        before = (self.context.workspace_id, self.context.tab_id)
        # `refresh()` keeps the old ids when the call fails, so a dead
        # socket leaves the overlay open rather than closing it.
        self.context.refresh()
        after = (self.context.workspace_id, self.context.tab_id)
        return after != before

    def _enter(self, layer_id):
        if layer_id == "reference":
            self.stack.append("reference")
            self.layer_id = "reference"
        elif layer_id in self.tree.layers:
            self.stack.append(layer_id)
            self.layer_id = layer_id
        else:
            return
        self._reset_view()
        if layer_id == custom_mod.LAYER_ID:
            self._open_custom()

    def _open_custom(self, refetch=True):
        """Fill the config layer: the flags, then the commands and actions.

        The plugins' actions are fetched here, not on every render: a render
        happens on every keystroke, and a socket round trip per keystroke
        would make the overlay feel like it is lagging. Entering the layer
        again fetches them again, so the list is never staler than the last
        visit -- the same rule the navigatr follows. A toggle fills the layer
        again from the last fetch (`refetch=False`).
        """
        layer = self.tree.layers.get(custom_mod.LAYER_ID)
        if layer is None:
            return
        if refetch or self.custom_fetch is None:
            self.custom_fetch = custom_mod.fetch(self.context.client)
        plugin_actions, plugins, error = self.custom_fetch
        if self.custom_base_items is None:
            # The items the tree had for this layer, kept: a user who gave
            # the layer items of their own keeps them.
            self.custom_base_items = list(layer.items)
        taken = set(item.key for item in self.custom_base_items if item.key)
        flag_rows = self._flag_items(taken)
        # The keys of the flags and of the user's own items are theirs: an
        # entry must not be given one, or two rows answer to the same key.
        entries, skipped = custom_mod.build(
            self.tree.keymap,
            plugin_actions,
            plugins,
            taken=sorted(taken),
        )
        custom_rows = list(self.custom_base_items) + [
            tree_mod.Item(
                key=entry.key,
                desc=entry.desc,
                action=entry.action,
                layer=custom_mod.LAYER_ID,
                chord=entry.chord,
                note=entry.note,
            )
            for entry in entries
        ]
        if custom_rows:
            custom_rows.insert(0, self._section("custom"))
        layer.items = flag_rows + custom_rows
        self.custom_entries = {entry.key: entry for entry in entries if entry.key}
        self.custom_count = len(entries)
        self.custom_error = error
        self.custom_skipped = skipped
        self.custom_unkeyed = len(custom_mod.unkeyed(entries))

    @staticmethod
    def _section(group):
        """The heading of a section of the config layer."""
        item = tree_mod._group_heading(group)
        item.layer = custom_mod.LAYER_ID
        return item

    def _flag_items(self, taken):
        """The config layer's flag rows: the tools, then Herdr's settings.

        Each row's chord column is its state, so a toggle is seen at once.
        The keys are added to `taken`. Herdr's settings have fixed uppercase
        keys; a tool keeps its root key when it is free here, and takes the
        next free key when not.
        """
        herdr_rows = []
        states = flags_mod.read_herdr(keymap_path())
        for flag in flags_mod.HERDR_FLAGS:
            if flag.key in taken:
                continue
            taken.add(flag.key)
            herdr_rows.append(
                tree_mod.Item(
                    key=flag.key, desc=flag.desc, action=flags_mod.HERDR_FLAG,
                    layer=custom_mod.LAYER_ID, value=flag.id, keep=True,
                    chord=flags_mod.state_text(states[flag.id]),
                )
            )
        tools = []
        for place, entry in enumerate(self.tree.tools):
            key = entry.key if len(entry.key) == 1 and entry.key not in taken else ""
            if not key:
                key = custom_mod.key_for(0, taken)
            if key:
                taken.add(key)
            tools.append(
                tree_mod.Item(
                    key=key, desc=entry.name, action=flags_mod.TOOL_FLAG,
                    layer=custom_mod.LAYER_ID, value=str(place), keep=True,
                    chord=flags_mod.state_text(entry.enabled),
                )
            )
        rows = []
        if tools:
            rows.append(self._section("tools"))
            rows.extend(tools)
        if herdr_rows:
            rows.append(self._section("herdr"))
            rows.extend(herdr_rows)
        return rows

    def _toggle(self, item):
        """Toggle a flag: write its one line, and show the new state."""
        if item.action == flags_mod.TOOL_FLAG:
            self._toggle_tool(item)
            return
        flag = flags_mod.herdr_flag(item.value)
        if flag is None:
            return
        value, error = flags_mod.toggle_herdr(keymap_path(), flag)
        if error:
            self.message, self.message_kind = error, "err"
            return
        item.chord = flags_mod.state_text(value)
        # The file is written; the reload makes it live. Its diagnostics
        # say when Herdr did not take it, and the overlay has to say so.
        result, problem = safe_call(
            self.context.client, "server.reload_config", {}, "cannot reload the config"
        )
        if not problem and isinstance(result, dict):
            status = result.get("status")
            if status not in (None, "applied"):
                problem = "the reload was %s: %s" % (
                    status, "; ".join(result.get("diagnostics") or []) or "no word why"
                )
        if problem:
            self.message = "%s set to %s, but %s" % (
                flag.desc, flags_mod.state_text(value), problem
            )
            self.message_kind = "err"
            return
        self.message = "%s %s" % (flag.desc, flags_mod.state_text(value))
        self.message_kind = "ok"

    def _toggle_tool(self, item):
        try:
            entry = self.tree.tools[int(item.value)]
        except (ValueError, IndexError):
            return
        enabled = not entry.enabled
        error = flags_mod.set_tool_enabled(
            flags_mod.user_layers_path(), entry.name, entry.key, enabled
        )
        if error:
            self.message, self.message_kind = error, "err"
            return
        # The root lists the tool, or stops listing it and its split key:
        # the tree is built again from the file just written.
        args = self.tree.build_args
        self.tree = tree_mod.build(
            keymap=self.tree.keymap,
            definition_path=args.get("definition_path"),
            labels=args.get("labels"),
        )
        self.custom_base_items = None
        self._open_custom(refetch=False)
        self.message = "%s %s" % (entry.name, "on" if enabled else "off")
        self.message_kind = "ok"

    def _up(self):
        if self.stack:
            self.stack.pop()
            self.layer_id = self.stack[-1] if self.stack else "root"
        else:
            self.running = False
            return
        self._reset_view()
        if self.layer_id == "root":
            self._read_root()

    def _reset_view(self):
        """A new layer starts at the top, with no filter.

        The filter belongs to the layer it was typed in: it hides rows of
        that layer, and it says nothing about the next one.
        """
        self.scroll = 0
        self.filtering = False
        self.filter_draft = ""
        self.filter_query = ""

    # -- main loop ----------------------------------------------------------

    def run(self):
        if termios is None or not self._stdin.isatty():
            self.out.write("managr needs a terminal" + NL)
            return 1

        fd = self._stdin.fileno()
        old = termios.tcgetattr(fd)
        self._install_signal_handlers(fd, old)
        reader = KeyReader(fd)
        try:
            tty.setraw(fd)
            self._read_root()
            self.render()
            while self.running:
                if not self._key_waiting(fd):
                    # Nothing pressed for a while: the session may have moved
                    # under the overlay (a click on another workspace).
                    self._check_while_idle()
                    continue
                try:
                    data = os.read(fd, 64)
                except OSError:
                    break
                if not data:
                    break
                # One read can hold several keystrokes, or half of one, so the
                # reader hands them over one at a time.
                reader.feed(data)
                for key in reader.keys():
                    self.handle(key)
                    if not self.running:
                        break
                    self.render()
        finally:
            self._restore(fd, old)
            self._clear_screen()
        if self._handover is not None:
            if self._handover.pane and self._spawn_launcher(self._handover):
                # The popup slot is free once this process ends; the
                # launcher is waiting for that.
                return 0
            return self._hand_over(fd, self._handover)
        return 0

    @staticmethod
    def _spawn_launcher(handover):
        """Start the launcher for the handover's pane. False when it cannot.

        The custom pane is told what to run; a bundled pane already knows.
        """
        if handover.pane == tuipopup.CUSTOM_PANE:
            return tuipopup.spawn_launcher(
                handover.title, handover.cwd, argv=handover.argv
            )
        return tuipopup.spawn_launcher(handover.title, handover.cwd)

    def _hand_over(self, fd, handover):
        """Replace the overlay with the program. It does not come back.

        A popup is a session singleton and a second one is refused, so the
        program cannot have a popup of its own: it takes this one, and the
        popup closes when it quits -- which is when this process ends,
        because the program *is* this process by then. There is no
        child to wait for and no overlay to draw again.

        Called after the terminal is restored (cooked settings, default
        SIGINT, a clear screen), so the program starts on the terminal the
        user's own shell would give it, and ctrl-c reaches it.
        """
        # Keys typed while the overlay was going away were the overlay's;
        # left in the queue they would be the program's first keystrokes.
        try:
            termios.tcflush(fd, termios.TCIFLUSH)
        except (termios.error, OSError):
            pass
        # The name goes to the terminal as its title. The program may set
        # its own over it, and whether Herdr shows it on the popup is
        # Herdr's to say. Control characters are the terminal's, not the
        # title's: one would end the escape early.
        title = "".join(
            c for c in handover.title if unicodedata.category(c) != "Cc"
        )
        try:
            self.out.write("\x1b]2;%s\x07" % title)
            self.out.flush()
        except (OSError, ValueError):
            pass
        # CPython ignores SIGPIPE and SIGXFSZ, and an ignored disposition
        # survives exec: the program and everything it spawns would run
        # with them ignored (`git log | head` would report EPIPE instead of
        # dying quietly). A shell, and `subprocess`, put them back.
        for signum in (signal.SIGPIPE, signal.SIGXFSZ):
            try:
                signal.signal(signum, signal.SIG_DFL)
            except (OSError, ValueError, AttributeError):
                pass
        try:
            os.chdir(handover.cwd)
            os.execvp(handover.argv[0], list(handover.argv))
        except OSError as exc:
            # The program was checked before the overlay left, so this is a
            # race (it was removed since). The overlay is gone and cannot
            # say so on its own screen: stderr is where the popup's last
            # words go.
            sys.stderr.write("managr: could not start %s: %s\n" % (handover.title, exc))
            return 1

    def _install_signal_handlers(self, fd, old):
        """Restore the terminal when a signal kills us.

        `finally` does not run when the process is killed by a signal, so a
        SIGTERM would leave the tty in raw mode. That matters if the overlay is
        ever hosted in a normal pane rather than a popup: the user's shell
        would come back with echo and line editing switched off.

        """
        def handler(signum, frame):
            # TCSANOW, not TCSADRAIN: draining waits for pending output to be
            # written, and if the reader is not keeping up that wait can block
            # inside a signal handler forever, hanging the process instead of
            # letting it die.
            #
            # Nothing else happens here either: no escape sequences, no
            # flush. A write blocks the same way a drain does, and a signal
            # handler that blocks means the process ignores the signal and
            # needs SIGKILL.
            self._restore(fd, old, drain=False)
            # Re-raise with the default disposition so the exit status is
            # honest about how the process died.
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            try:
                signal.signal(signum, handler)
            except (OSError, ValueError):
                pass

    def _restore(self, fd, old, drain=True):
        """Put the terminal back the way we found it.

        Safe to call from a signal handler: it touches the terminal's
        settings and the signal dispositions, and nothing else.
        """
        when = termios.TCSADRAIN if drain else termios.TCSANOW
        try:
            termios.tcsetattr(fd, when, old)
        except (termios.error, OSError):
            pass
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            try:
                signal.signal(signum, signal.SIG_DFL)
            except (OSError, ValueError):
                pass

    def _clear_screen(self):
        """Wipe the overlay's output.

        Not called from the signal handler: a write there blocks when the
        pty's buffer is full, and a blocked signal handler means the process
        never dies. The popup is being torn down anyway, so losing the wipe
        costs nothing.
        """
        try:
            self.out.write("\x1b[0m\x1b[2J\x1b[H")
            # The cursor was hidden while the overlay drew its list, and
            # the terminal it was hidden in is the user's own: it has to
            # be given back.
            self.out.write(SHOW_CURSOR)
            self.out.flush()
        except (OSError, ValueError):
            pass
