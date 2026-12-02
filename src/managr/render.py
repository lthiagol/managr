"""The overlay's render path: the layout, the body of a layer, the root's
sections and an item row.

A mixin of `overlay.Overlay`: it reads and writes the overlay's state.
"""

import os

from . import actions as actions_mod
from . import custom as custom_mod
from . import navigatr as navigatr_mod
from . import table
from . import tree as tree_mod
from .screen import (
    AGENTS_HINT,
    CELL_GAP,
    DETAIL_ROWS,
    FRAME_ROWS,
    HIDE_CURSOR,
    ITEM_COLUMNS,
    MIN_DETAIL_HEIGHT,
    MIN_FRAME_WIDTH,
    NL,
    PLAIN_ROWS,
    ROOT_GO_TO,
    ROOT_LAYERS,
    ROOT_TOOLS,
    ROW_INDENT,
    SHOW_CURSOR,
    SPLIT_NOTE,
    _fit_hint,
    _pad_cell,
    _root_section,
)
from .table import truncate


class RenderMixin:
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
