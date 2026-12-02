"""The row composers: `_navigatr_line`, `_agent_line` and `_fit_row`, and the
painting they share.

A mixin of `overlay.Overlay`. How a row is drawn is in docs/design.md.
"""

from . import navigatr as navigatr_mod
from . import table
from .screen import DEFAULT_BRANCH, DEFAULT_COLLAPSED, ROW_INDENT, STATUS_WORD_WIDTH, TREE_LABEL_FLOOR


class RowsMixin:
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
