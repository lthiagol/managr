"""The overlay's chrome: the root's context lines, the borders, the
breadcrumb, the position badge and the footers.

A mixin of `overlay.Overlay`.
"""

from . import navigatr as navigatr_mod
from . import table
from . import tree as tree_mod
from .screen import (
    AGENTS_TITLE,
    FILTER_KEY,
    FRAME_BOTTOM_LEFT,
    FRAME_BOTTOM_RIGHT,
    FRAME_HORIZONTAL,
    FRAME_TOP_LEFT,
    FRAME_TOP_RIGHT,
    FRAME_VERTICAL,
    ROW_INDENT,
    _first_that_fits,
)
from .table import truncate


class ChromeMixin:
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
