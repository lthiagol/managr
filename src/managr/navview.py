"""The navigatrs inside the overlay: the visible rows, the folds, the cursor,
the keys, and rearranging.

A mixin of `overlay.Overlay`; `navigatr.py` builds the rows it shows.
"""

from . import navigatr as navigatr_mod
from .screen import FILTER_KEY, FOLD_KEYS


class NavigatrMixin:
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
