"""The layers' own states: the filter, the scrolled window, the input line,
running an item, and the custom and config layers.

A mixin of `overlay.Overlay`.
"""

from . import actions as actions_mod
from . import custom as custom_mod
from . import flags as flags_mod
from . import table
from . import tree as tree_mod
from .client import failure, safe_call
from .keymap import user_config_path as keymap_path
from .keyread import (
    CTRL_U,
    SCROLL_KEYS,
)
from .screen import (
    FILTER_KEY,
    FRAME_ROWS,
    PLAIN_ROWS,
)
from .table import truncate


class LayerMixin:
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
