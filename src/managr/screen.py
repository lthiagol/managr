"""The overlay's screen: the frame, the layout constants and the small
helpers the row composers share.
"""

import re

from . import actions as actions_mod
from . import table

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
