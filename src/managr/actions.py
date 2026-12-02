"""Map Herdr action names onto socket calls.

The overlay shows Herdr's own actions, but it cannot press Herdr's keys:
`pane.send_keys` writes into a pane's PTY and Herdr's key handling sits
upstream of that. So instead, each action we want to run from the overlay gets
an executor here that performs the equivalent socket call.

Actions with no executor are *hint rows*: the overlay shows the Herdr chord and
says to press it yourself. That covers Herdr's own UI surfaces -- the settings
panel, the session navigator, the native help, the sidebar toggle, detach --
which have no socket method at all.

Each executor returns an `Outcome` telling the overlay what to show and
whether to stay open. Staying open is right for repeatable verbs (move focus
around) and wrong for one-shots (split, close), so the default is to close and
the repeatable ones opt back in.

**The map is data, so it can be checked.** Every action is described by
`Call`s -- a method and the parameters it would send -- and the executor is a
thin wrapper around that description. That is what lets `scripts/api_check.py`
ask a running server whether the call would be accepted, instead of the map
being a pile of hand-written socket calls that were only ever checked against
the documentation.

The reason to describe the parameters rather than pass them inline: Herdr's
parameter objects do not forbid extra fields, so a call with a wrong name is
*accepted and ignored*. `pane.close` with `pane` instead of `pane_id` would
not be refused -- it would close nothing, and the overlay would say "pane
closed" all the same.
"""

import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass

from . import tuipopup
from .client import HerdrError, HerdrUnavailable

# The actions Herdr has but no socket method exposes, and therefore no
# executor. Listed here so the overlay can say so honestly instead of looking
# broken.


class Unreachable:
    """An action Herdr owns, with no socket method to run it.

    `search` is what to look for in the method names: the noun of the action
    ("copy" for `copy_mode`, "settings" for `settings`). `known` holds the
    methods that do match but do not reach the action -- the copy primitives
    are not a way to enter copy mode -- and why each one is not enough.

    The point of the search is that the claim is *measured*: when Herdr grows
    a method for one of these, the method shows up and the list is wrong.
    """

    def __init__(self, note, search=(), known=None):
        self.note = note
        self.search = tuple(search)
        self.known = dict(known or {})

    def __str__(self):
        return self.note


UNREACHABLE = {
    "help": Unreachable("Herdr's own keybind panel", ("help", "keybind")),
    "settings": Unreachable("Herdr's settings UI", ("settings",)),
    "goto": Unreachable("the session navigator", ("goto", "navigator")),
    "toggle_sidebar": Unreachable("the sidebar toggle", ("sidebar",)),
    "detach": Unreachable("detaching the client", ("detach",)),
    "copy_mode": Unreachable(
        # 0.9.5 has the copy *primitives*: pane.copy_motion, pane.copy_search
        # and pane.selection.read move a cursor and read a selection. None of
        # them enters the mode, so the mode is still Herdr's to press.
        "copy mode (0.9.5 has the copy primitives, not a way to enter the mode)",
        ("copy", "selection"),
        {
            "pane.copy_motion": "moves a cursor you give it, it does not enter the mode",
            "pane.copy_search": "searches a selection, it does not enter the mode",
            "pane.selection.read": "reads a selection, it does not enter the mode",
        },
    ),
    "resize_mode": Unreachable(
        "interactive resize mode",
        ("resize",),
        {
            "pane.resize": "a one-shot resize, not the interactive mode",
        },
    ),
    "open_notification_target": Unreachable(
        "the notification target",
        ("notification",),
        {
            "notification.show": "posts a notification, it does not open one",
        },
    ),
}


class Outcome:
    """What happened, and what the overlay should do next.

    `kind` is "ok" or "err": a refusal is not a success, and the overlay
    colours the message to say which one it was.
    """

    def __init__(self, message="", keep_open=False, close=False, kind="ok", handover=None):
        self.message = message
        self.keep_open = keep_open
        self.close = close
        self.kind = kind
        # A `Handover`: the overlay is to be replaced by a program. Only
        # the overlay owns the terminal, so it is the overlay that does it.
        self.handover = handover


# Herdr reports "nothing happened" as `changed: false` plus a reason. Without
# this, pressing a direction that has no neighbour looks exactly like a
# successful move, and the user is left wondering whether the key registered.
REASONS = {
    "no_neighbor": "nothing that way",
    "same_pane": "already there",
    "not_found": "that is gone",
    "cross_tab": "not in this tab",
    "single_pane": "only one pane",
    "already_zoomed": "already zoomed",
    "already_unzoomed": "not zoomed",
    "not_zoomed": "not zoomed",
    "no_pane": "no pane",
    "invalid": "not possible right now",
}


def _result_of(result):
    """Some methods nest their outcome under a key; find the one that has it."""
    if not isinstance(result, dict):
        return {}
    if "changed" in result:
        return result
    for value in result.values():
        if isinstance(value, dict) and "changed" in value:
            return value
    return result


def _describe(result, ok_message):
    """Turn a socket result into an Outcome, saying so when nothing happened.

    When an action was a no-op the overlay stays open: the user meant to move
    somewhere, and the useful next move is another key, not closing the menu.
    """
    payload = _result_of(result)
    if payload.get("changed") is False:
        reason = payload.get("reason")
        text = REASONS.get(reason, reason or "nothing happened")
        return Outcome(text, keep_open=True)
    return Outcome(ok_message)


# -- the map ----------------------------------------------------------------


class Call:
    """One socket call, described as data.

    `params` maps a parameter name to either a literal or a reference to the
    context (`"$pane_id"` and friends -- see `CONTEXT_VALUES`). `result_key`
    is the field of the response the call reads, for the calls that list.
    """

    def __init__(self, method, params=None, result_key=""):
        self.method = method
        self.params = dict(params or {})
        self.result_key = result_key

    def __repr__(self):
        return "Call(%r, %r)" % (self.method, self.params)


# A parameter that comes from the context rather than from a literal: the
# focused pane, the value the user typed, the id an action worked out from an
# earlier call. The type is what Herdr's schema has to accept.
#
# Each entry is (JSON type, resolver, values). `values` is what the placeholder
# can send, when that is a short fixed list: api_check checks it against an
# enum parameter. None means the value is an id or the user's own text, which
# no enum can be measured against.
# The two ways a pane can be split into a tab it is dropped into. Herdr
# requires one of them: a pane that lands in a tab is a split of it. Defined
# here, not in navigatr, because navigatr imports this module; navigatr
# re-exports it so the two cannot differ.
SPLIT_DIRECTIONS = ("right", "down")

CONTEXT_VALUES = {
    "$pane_id": ("string", lambda ctx, value, computed: ctx.pane_id, None),
    "$tab_id": ("string", lambda ctx, value, computed: ctx.tab_id, None),
    "$workspace_id": ("string", lambda ctx, value, computed: ctx.workspace_id, None),
    # The directory of the pane the overlay was opened from, and what the
    # split of a TUI is told: the id of the pane it made, and the command
    # line to type into it.
    "$cwd": ("string", lambda ctx, value, computed: ctx.cwd, None),
    "$new_pane": ("string", lambda ctx, value, computed: computed.get("new_pane"), None),
    "$text": ("string", lambda ctx, value, computed: computed.get("text"), None),
    "$value": ("string", lambda ctx, value, computed: value, None),
    "$title": ("string", lambda ctx, value, computed: value or "managr", None),
    "$target": ("string", lambda ctx, value, computed: computed.get("target"), None),
    "$index": ("integer", lambda ctx, value, computed: computed.get("index"), None),
    # The plugin action the custom layer is running. The rows of that layer
    # are not keymap actions: they are the user's own commands and the
    # plugins' actions, and the overlay says which entry a key stands for
    # before it runs it.
    "$plugin_id": (
        "string",
        lambda ctx, value, computed: _entry_field(ctx, "plugin_id"),
        None,
    ),
    "$plugin_action_id": (
        "string",
        lambda ctx, value, computed: _entry_field(ctx, "action_id"),
        None,
    ),
    # The ids a rearranging call takes from the row the navigatr picked, not
    # from the focus: the tab a pane lands in, the space a new tab is made in,
    # and the split and the label of that destination.
    "$tab": ("string", lambda ctx, value, computed: computed.get("tab"), None),
    "$space": ("string", lambda ctx, value, computed: computed.get("space"), None),
    "$split": (
        "string",
        lambda ctx, value, computed: computed.get("split"),
        SPLIT_DIRECTIONS,
    ),
    "$label": ("string", lambda ctx, value, computed: computed.get("label"), None),
}


def _entry_field(ctx, name):
    """A field of the custom entry the overlay is running, or ""."""
    entry = getattr(ctx, "entry", None)
    return str(getattr(entry, name, "") or "")


def _resolve(params, ctx, value, computed=None):
    """The parameters a call would send, with the context's values filled in.

    An object inside the parameters is filled in too: `pane.move` takes its
    destination as one, and the destination's ids come from the same place.
    """
    computed = computed or {}
    out = {}
    for name, spec in params.items():
        out[name] = _resolve_value(spec, ctx, value, computed)
    return out


def _resolve_value(spec, ctx, value, computed):
    if isinstance(spec, dict):
        return _resolve(spec, ctx, value, computed)
    if isinstance(spec, str) and spec.startswith("$"):
        return CONTEXT_VALUES[spec][1](ctx, value, computed)
    return spec


def resolve(params, ctx=None, value=None, computed=None):
    """The parameters a call would send.

    The public face of `_resolve`, for the callers that hold a call and no
    context to run it in -- the list calls, whose parameters are literals.
    """
    return _resolve(params, ctx, value, computed)


class Action:
    """What an action does, described as data.

    `calls` are the socket calls it makes, in order. `destructive` says it
    creates or closes something. `safe` says it may be called on a live
    session: it only moves the focus or reads the state. `needs_input` is the
    prompt the overlay shows before it runs, if any.

    `runner` is the one thing that is not data: the few actions whose second
    call depends on the answer to the first. It is handed the action, so it
    takes the method and the parameter names from the declaration above.
    """

    def __init__(
        self,
        name,
        calls,
        destructive=False,
        safe=False,
        needs_input=None,
        message="",
        keep_open=False,
        describe=False,
        runner=None,
        offset=0,
    ):
        self.name = name
        self.calls = list(calls)
        self.destructive = destructive
        self.safe = safe
        self.needs_input = needs_input
        self.message = message
        self.keep_open = keep_open
        self.describe = describe
        self.runner = runner
        self.offset = offset

    @property
    def method(self):
        """The method that does the work: the last call of the action.

        An action that makes no socket call -- a shell command is a local
        process -- has none, and says so.
        """
        if not self.calls:
            return "(local)"
        return self.calls[-1].method

    def __repr__(self):
        return "Action(%r, %r)" % (self.name, self.method)


# The calls that read the session. They are shared by the actions that need
# them, so the method and its parameters are written down once.
LIST_TABS = Call("tab.list", {"workspace_id": "$workspace_id"}, result_key="tabs")
LIST_WORKSPACES = Call("workspace.list", {}, result_key="workspaces")
LIST_AGENTS = Call("agent.list", {}, result_key="agents")

# The calls the custom layer fetches its rows with: the actions of every
# installed plugin, and the plugins themselves -- the list says which of them
# are enabled.
LIST_PLUGIN_ACTIONS = Call("plugin.action.list", {}, result_key="actions")
LIST_PLUGINS = Call("plugin.list", {}, result_key="plugins")

# The calls the navigatr makes. They are not actions: the navigatr picks its
# destination in the tree and not in a layer. They are declared here anyway,
# so the navigatr sends what the map says, and api_check measures them: a
# parameter the navigatr sent under a name Herdr ignores would otherwise do
# nothing, and say it worked.
#
# The ids are placeholders the navigatr fills in from the row it picked (the
# "$target", "$tab", "$space" ... of CONTEXT_VALUES), so nothing is typed out
# twice.
LIST_ALL_TABS = Call("tab.list", {}, result_key="tabs")
LIST_PANES = Call("pane.list", {}, result_key="panes")

# The four lists in one read. The navigatr and the root take the session from
# it, so within one view the four lists are one moment; a server without the method gets the four
# list calls instead (navigatr._read_lists).
SNAPSHOT = Call("session.snapshot", {}, result_key="snapshot")

FOCUS_SPACE = Call("workspace.focus", {"workspace_id": "$target"})
FOCUS_TAB = Call("tab.focus", {"tab_id": "$target"})
FOCUS_PANE = Call("pane.focus", {"pane_id": "$target"})
FOCUS_AGENT = Call("agent.focus", {"target": "$target"})

MOVE_TAB = Call("tab.move", {"tab_id": "$target", "insert_index": "$index"})
# A pane goes into a tab it is split into, or into a new tab of a space: the
# two destinations are two calls, because they are two shapes of object.
MOVE_PANE = Call(
    "pane.move",
    {
        "pane_id": "$target",
        "destination": {"type": "tab", "tab_id": "$tab", "split": "$split"},
        "focus": False,
    },
)
MOVE_PANE_TO_SPACE = Call(
    "pane.move",
    {
        "pane_id": "$target",
        "destination": {"type": "new_tab", "workspace_id": "$space", "label": "$label"},
        "focus": False,
    },
)

# The calls that are not part of any action: they fetch data rather than
# doing something, or they are the navigatr's. The check covers them too,
# because a method Herdr does not have is a method Herdr does not have,
# whatever it is called from.
EXTRA_CALLS = {
    "list_plugin_actions": LIST_PLUGIN_ACTIONS,
    "list_plugins": LIST_PLUGINS,
    "navigatr_spaces": LIST_WORKSPACES,
    "navigatr_tabs": LIST_ALL_TABS,
    "navigatr_panes": LIST_PANES,
    "navigatr_agents": LIST_AGENTS,
    "navigatr_snapshot": SNAPSHOT,
    "navigatr_focus_space": FOCUS_SPACE,
    "navigatr_focus_tab": FOCUS_TAB,
    "navigatr_focus_pane": FOCUS_PANE,
    "navigatr_focus_agent": FOCUS_AGENT,
    "move_pane": MOVE_PANE,
    "move_pane_to_space": MOVE_PANE_TO_SPACE,
    "move_tab": MOVE_TAB,
}


class Context:
    """Everything an executor needs: the client and where we are."""

    def __init__(self, client, workspace_id=None, tab_id=None, pane_id=None, cwd=None):
        self.client = client
        self.workspace_id = workspace_id
        self.tab_id = tab_id
        self.pane_id = pane_id
        # The focused pane's working directory. Herdr runs a shell command
        # from there, and so does the overlay.
        self.cwd = cwd
        # The custom entry the overlay is running, if any: the plugin action
        # to invoke, or the user's own command. The overlay sets it before it
        # runs an entry, and the executors read what they need from it.
        self.entry = None

    def refresh(self):
        """Re-read the focused ids. Focus changes under us after any action."""
        try:
            result = self.client.call("pane.current")
        except (HerdrError, HerdrUnavailable):
            return
        pane = result.get("pane") or {}
        self.pane_id = pane.get("pane_id") or self.pane_id
        self.tab_id = pane.get("tab_id") or self.tab_id
        self.workspace_id = pane.get("workspace_id") or self.workspace_id
        self.cwd = pane.get("cwd") or pane.get("foreground_cwd") or self.cwd


# -- the runners ------------------------------------------------------------
#
# One per action that cannot be a single call. Each one takes the method and
# the parameter names from the declaration, so the two cannot drift apart.


def _format(template, value):
    """The message an action shows, with the typed value in it if it takes one."""
    if "%" in template:
        return template % value
    return template


def _outcome(action, result, value):
    """The Outcome of an action that made its call."""
    if action.describe:
        # The move did nothing: say so, and stay open, because the useful
        # next move is another key.
        return _describe(result, action.message)
    return Outcome(_format(action.message, value), keep_open=action.keep_open)


def _list_then_focus(action, ctx, value, *, empty, id_keys, pick, shown):
    """List the things, pick one and focus it: the shape the runners share.

    `pick` takes the list and returns the index of the entry the user meant,
    or None when the typed value is not a number. `id_keys` are the fields
    that hold the id the focus call takes, the first one that is set wins.
    `shown` says what the overlay reports the focus went to.
    """
    list_call, focus_call = action.calls
    items = ctx.client.call(
        list_call.method, _resolve(list_call.params, ctx, value)
    ).get(list_call.result_key, [])
    if not items:
        return Outcome(empty)
    index = pick(items)
    if index is None:
        # A typed word is refused with a word. Converting it raised, and the
        # overlay said "raised ValueError" about a key the user had pressed.
        return Outcome("%s is not a number" % value, keep_open=True, kind="err")
    item = items[index]
    target = next((str(item[key]) for key in id_keys if item.get(key)), "")
    ctx.client.call(
        focus_call.method,
        _resolve(focus_call.params, ctx, value, {"target": target}),
    )
    return Outcome(shown(item, target), keep_open=True)


def _step(items, id_key, current, offset):
    """The index `offset` places from the current item, wrapping around.

    When the current item is not in the list it counts from the first one.
    """
    index = next((i for i, item in enumerate(items) if item.get(id_key) == current), 0)
    return (index + offset) % len(items)


def _numbered(value, count):
    """The index a typed 1-based number names, kept in the list; None if it is not a number."""
    try:
        number = int(value or 1)
    except (TypeError, ValueError):
        return None
    return max(0, min(count - 1, number - 1))


def _labelled(item, target):
    """A tab or a space is shown by its label, and by its id when it has none."""
    return item.get("label") or target


def _agent_name(item, target):
    return item.get("agent", "agent")


def _run_relative_tab(action, ctx, value):
    """Focus the tab before or after this one, wrapping around."""
    return _list_then_focus(
        action,
        ctx,
        value,
        empty="no tabs",
        id_keys=("tab_id",),
        pick=lambda tabs: _step(tabs, "tab_id", ctx.tab_id, action.offset),
        shown=_labelled,
    )


def _run_relative_workspace(action, ctx, value):
    """Focus the space before or after this one, wrapping around."""
    return _list_then_focus(
        action,
        ctx,
        value,
        empty="no workspaces",
        id_keys=("workspace_id",),
        pick=lambda spaces: _step(spaces, "workspace_id", ctx.workspace_id, action.offset),
        shown=_labelled,
    )


def _run_switch_tab(action, ctx, value):
    """Jump to a tab by its 1-based number in the current workspace."""
    return _list_then_focus(
        action,
        ctx,
        value,
        empty="no tabs",
        id_keys=("tab_id",),
        pick=lambda tabs: _numbered(value, len(tabs)),
        shown=_labelled,
    )


def _run_switch_workspace(action, ctx, value):
    """Jump to a workspace by its 1-based number."""
    return _list_then_focus(
        action,
        ctx,
        value,
        empty="no workspaces",
        id_keys=("workspace_id",),
        pick=lambda spaces: _numbered(value, len(spaces)),
        shown=_labelled,
    )


def _run_focus_agent(action, ctx, value):
    """Focus an agent by its 1-based number."""
    return _list_then_focus(
        action,
        ctx,
        value,
        empty="no agents",
        # An agent is focused by its pane. An agent the list gives no pane for
        # is focused by its name, as it always was.
        id_keys=("pane_id", "agent"),
        pick=lambda agents: _numbered(value, len(agents)),
        shown=_agent_name,
    )


def _run_move_tab(action, ctx, value):
    """Move this tab one place along the tab bar."""
    list_call, move_call = action.calls
    tabs = ctx.client.call(
        list_call.method, _resolve(list_call.params, ctx, value)
    ).get(list_call.result_key, [])
    index = next((i for i, t in enumerate(tabs) if t.get("tab_id") == ctx.tab_id), 0)
    target = max(0, min(len(tabs) - 1, index + action.offset))
    if target == index:
        return Outcome("already at the end", keep_open=True)
    # `tab.move` puts the tab BEFORE the tab at that index, and it counts
    # the moved tab as still being in the list. So the index that lands the
    # tab AT `target` is `target` when it is moving backwards, and one more
    # when it is moving forwards.
    #
    # Measured against a live server: a tab at index 1 with `insert_index`
    # 2 stayed at index 1, and with `insert_index` 3 moved to index 2.
    insert_index = target if target < index else target + 1
    ctx.client.call(
        move_call.method, _resolve(move_call.params, ctx, value, {"index": insert_index})
    )
    return Outcome("moved", keep_open=True)


def _run_declared(action):
    """The thin runner: make the declared call with the declared parameters."""
    call = action.calls[0]

    def run(ctx, value=None):
        result = ctx.client.call(call.method, _resolve(call.params, ctx, value))
        return _outcome(action, result, value)

    return run


# -- the custom layer's runners ---------------------------------------------
#
# The rows of the custom layer are not keymap actions: they are the user's
# own commands and the actions of the installed plugins. They still run
# through this map, so there is one mechanism and not two.


def _run_plugin_action(action, ctx, value):
    """Invoke a plugin action.

    **The action is started, not awaited.** `plugin.action.invoke`
    launches the action's own process and returns as soon as it is
    launched: the log record it hands back says `status: "running"`, and
    the outcome only turns up later in `plugin.log.list`. So whatever
    happens *inside* that process is not in the invoke's answer -- a
    plugin action that wants a popup of its own is refused with
    `ui_busy` in the action's process, while the invoke itself succeeds.

    So the overlay says the action was *started*, not that it ran: it
    cannot know the outcome, and a message that claims the action ran is
    a lie the user acts on.
    """
    call = action.calls[0]
    ctx.client.call(call.method, _resolve(call.params, ctx, value))
    entry = getattr(ctx, "entry", None)
    title = str(getattr(entry, "desc", "") or "")
    return Outcome(("started %s" % title).strip(), keep_open=True)


def _herdr_bin_path(env):
    """The path of Herdr's own binary, the way a custom command wants it.

    Herdr's docs say a custom command receives `HERDR_BIN_PATH`. The
    overlay is launched by the server, so it usually inherits the
    variable -- but "usually" is not a contract, and the user's own
    command is the thing that needs it, so the path is worked out rather
    than inherited by accident.
    """
    existing = str(env.get("HERDR_BIN_PATH") or "").strip()
    if existing:
        return existing
    return shutil.which("herdr") or ""


def _run_shell_command(action, ctx, value):
    """Run the user's own shell command, the way Herdr runs it.

    A `type = "shell"` command runs detached in the background, through
    `/bin/sh -lc`, and it does not block the key that started it. The
    overlay does the same: the command is a child process in a session of
    its own, and the overlay does not wait for it.

    It runs from the focused pane's working directory, the way Herdr runs
    it: a command that means "where am I" has to answer the same question
    Herdr would answer.

    The child's environment is Herdr's context: `HERDR_SOCKET_PATH`,
    `HERDR_BIN_PATH`, `HERDR_ACTIVE_WORKSPACE_ID`, `HERDR_ACTIVE_TAB_ID`,
    `HERDR_ACTIVE_PANE_ID` and `HERDR_ACTIVE_PANE_CWD` -- the six
    variables Herdr's docs promise a custom command. They are set here
    rather than inherited, because the overlay is the server's child and
    not the user's shell.

    The child's output goes nowhere: the overlay is a popup, and a line of
    the command's output would land in the middle of the frame.
    """
    entry = getattr(ctx, "entry", None)
    command = str(getattr(entry, "command", "") or "")
    if not command:
        return Outcome("there is no command to run", keep_open=True, kind="err")

    env = dict(os.environ)
    socket_path = str(getattr(ctx.client, "socket_path", "") or "")
    if socket_path:
        env["HERDR_SOCKET_PATH"] = socket_path
    bin_path = _herdr_bin_path(env)
    if bin_path:
        env["HERDR_BIN_PATH"] = bin_path
    for name, identifier in (
        ("HERDR_ACTIVE_WORKSPACE_ID", ctx.workspace_id),
        ("HERDR_ACTIVE_TAB_ID", ctx.tab_id),
        ("HERDR_ACTIVE_PANE_ID", ctx.pane_id),
        # The working directory is the same value the command runs from,
        # so a command that asks "where am I" gets the same answer from
        # the environment that it gets from the process.
        ("HERDR_ACTIVE_PANE_CWD", ctx.cwd),
    ):
        if identifier:
            env[name] = str(identifier)

    try:
        subprocess.Popen(
            ["/bin/sh", "-lc", command],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=ctx.cwd or None,
            # Its own session: the command is detached from the overlay's
            # terminal, and it outlives the overlay.
            start_new_session=True,
        )
    except OSError as exc:
        return Outcome(
            "could not run %r: %s" % (command, exc),
            keep_open=True,
            kind="err",
        )
    return Outcome("ran %r" % command, keep_open=True)


def _run_window_command(action, ctx, value):
    """A popup or a pane command cannot be run from inside the overlay.

    The overlay *is* a popup, and a popup is a singleton in Herdr: only one
    can be open, and the second attempt is refused with `ui_busy`. A pane
    command cannot be run from here either -- there is no socket method
    that opens a pane and runs a command in it.

    So the command is not attempted, and it does not fail silently: the
    user is told where the key is, because the key has to be pressed in
    Herdr.
    """
    entry = getattr(ctx, "entry", None)
    kind = str(getattr(entry, "command_type", "") or "window")
    chord = str(getattr(entry, "chord", "") or "the key it is bound to")
    reasons = {
        "popup": "the overlay is a popup, and only one can be open",
        "pane": "the overlay is a popup, and there is no way to open a pane from it",
    }
    reason = reasons.get(kind, "the overlay is a popup")
    return Outcome(
        "a %s command cannot be run from here: %s; press %s in herdr"
        % (kind, reason, chord),
        keep_open=True,
        kind="err",
    )


# -- the TUI entries --------------------------------------------------------
#
# A TUI entry is a program the root runs on a key: lazygit, btop, yazi, and
# whatever the user adds in `layers.toml`. The key runs it in the overlay's
# own popup; the same key, shifted, runs it in a split to the right.

# The names of the two actions the root lists a TUI entry under.
RUN_TUI = "run_tui"
RUN_TUI_SPLIT = "run_tui_split"


@dataclass
class Tui:
    """One TUI entry: the program, and the keys that run it."""

    key: str
    name: str
    command: tuple
    # The name of the glyph in the `[tui]` section of `icons.toml`.
    icon: str = ""
    # The key that runs it in a split. Empty when the root does not list it.
    split_key: str = ""
    # False when the config layer turned it off: the root does not list it.
    enabled: bool = True


@dataclass
class Handover:
    """What the overlay is replaced by: the program, where, and its name."""

    argv: tuple
    cwd: str
    title: str
    # The manifest pane that runs the program in a popup of its own, or "".
    # With one, the overlay closes and the pane opens; without, the program
    # replaces the overlay.
    pane: str = ""


def _tui_refusal(ctx):
    """The Outcome that says why the entry cannot run, or None.

    The program is checked first, because a missing program is the answer
    that tells the user what to do. Both the popup and the split check
    both, *before* anything happens: the overlay is not replaced and no
    pane is made for a program that cannot start.
    """
    entry = getattr(ctx, "entry", None)
    if entry is None or not entry.command:
        return Outcome("there is no command to run", keep_open=True, kind="err")
    if shutil.which(entry.command[0]) is None:
        return Outcome("%s is not installed" % entry.name, keep_open=True, kind="err")
    if not ctx.cwd or not os.path.isdir(ctx.cwd):
        return Outcome("no directory for this pane", keep_open=True, kind="err")
    return None


def _run_tui(action, ctx, value):
    """Run the program in the overlay's own popup, in the pane's directory.

    The overlay is a popup and a popup is a singleton: a second one is
    refused with `ui_busy`, and Herdr has no floating pane of any other
    kind. So the program takes the overlay's place -- the overlay hands its
    terminal over and is gone, and the popup closes when the program quits.
    The directory is the pane's (`ctx.cwd`), not the plugin's: the program
    shows what the user was working in.

    The Outcome only *asks*: the overlay owns the terminal, so the overlay
    restores it and replaces itself.
    """
    refusal = _tui_refusal(ctx)
    if refusal is not None:
        return refusal
    entry = ctx.entry
    return Outcome(
        "",
        handover=Handover(
            tuple(entry.command), ctx.cwd, entry.name, tuipopup.pane_for(entry)
        ),
    )


def _run_tui_split(action, ctx, value):
    """Run the program in a new pane to the right of the pane's.

    `pane.split` takes no command, so the program is typed into the new
    pane's shell, and the pane stays at the prompt when the program quits.
    The overlay closes at once: it does not wait for the program.
    """
    refusal = _tui_refusal(ctx)
    if refusal is not None:
        return refusal
    entry = ctx.entry
    split, send = action.calls
    made = ctx.client.call(split.method, _resolve(split.params, ctx, value))
    pane_id = (made.get("pane") or {}).get("pane_id") if isinstance(made, dict) else None
    if not pane_id:
        return Outcome("herdr did not say which pane it made", keep_open=True, kind="err")
    computed = {
        "new_pane": pane_id,
        "text": " ".join(shlex.quote(part) for part in entry.command) + "\n",
    }
    ctx.client.call(send.method, _resolve(send.params, ctx, value, computed))
    return Outcome("%s in a split" % entry.name)


def _executor(action):
    """The function the overlay runs for this action."""
    if action.runner is not None:
        return lambda ctx, value=None: action.runner(action, ctx, value)
    return _run_declared(action)


# -- the actions ------------------------------------------------------------


ACTIONS = {
    # -- pane actions ------------------------------------------------------
    "split_vertical": Action(
        "split_vertical",
        [Call("pane.split", {"direction": "right", "target_pane_id": "$pane_id", "focus": True})],
        destructive=True,
        message="split right",
    ),
    "split_horizontal": Action(
        "split_horizontal",
        [Call("pane.split", {"direction": "down", "target_pane_id": "$pane_id", "focus": True})],
        destructive=True,
        message="split down",
    ),
    "close_pane": Action(
        "close_pane",
        [Call("pane.close", {"pane_id": "$pane_id"})],
        destructive=True,
        message="pane closed",
    ),
    "focus_pane_left": Action(
        "focus_pane_left",
        [Call("pane.focus_direction", {"direction": "left"})],
        safe=True,
        describe=True,
        message="focus left",
    ),
    "focus_pane_down": Action(
        "focus_pane_down",
        [Call("pane.focus_direction", {"direction": "down"})],
        safe=True,
        describe=True,
        message="focus down",
    ),
    "focus_pane_up": Action(
        "focus_pane_up",
        [Call("pane.focus_direction", {"direction": "up"})],
        safe=True,
        describe=True,
        message="focus up",
    ),
    "focus_pane_right": Action(
        "focus_pane_right",
        [Call("pane.focus_direction", {"direction": "right"})],
        safe=True,
        describe=True,
        message="focus right",
    ),
    "swap_pane_left": Action(
        "swap_pane_left",
        [Call("pane.swap", {"direction": "left", "pane_id": "$pane_id"})],
        describe=True,
        message="swap left",
    ),
    "swap_pane_down": Action(
        "swap_pane_down",
        [Call("pane.swap", {"direction": "down", "pane_id": "$pane_id"})],
        describe=True,
        message="swap down",
    ),
    "swap_pane_up": Action(
        "swap_pane_up",
        [Call("pane.swap", {"direction": "up", "pane_id": "$pane_id"})],
        describe=True,
        message="swap up",
    ),
    "swap_pane_right": Action(
        "swap_pane_right",
        [Call("pane.swap", {"direction": "right", "pane_id": "$pane_id"})],
        describe=True,
        message="swap right",
    ),
    "resize_pane_left": Action(
        "resize_pane_left",
        [Call("pane.resize", {"direction": "left", "amount": 0.05})],
        describe=True,
        message="resize left",
    ),
    "resize_pane_down": Action(
        "resize_pane_down",
        [Call("pane.resize", {"direction": "down", "amount": 0.05})],
        describe=True,
        message="resize down",
    ),
    "resize_pane_up": Action(
        "resize_pane_up",
        [Call("pane.resize", {"direction": "up", "amount": 0.05})],
        describe=True,
        message="resize up",
    ),
    "resize_pane_right": Action(
        "resize_pane_right",
        [Call("pane.resize", {"direction": "right", "amount": 0.05})],
        describe=True,
        message="resize right",
    ),
    "zoom": Action(
        "zoom",
        [Call("pane.zoom", {"mode": "toggle", "pane_id": "$pane_id"})],
        describe=True,
        message="zoom toggled",
    ),
    "clear_pane": Action(
        "clear_pane",
        [Call("pane.clear", {"pane_id": "$pane_id"})],
        destructive=True,
        message="cleared",
    ),
    "edit_scrollback": Action(
        "edit_scrollback",
        [Call("pane.edit_scrollback", {"pane_id": "$pane_id"})],
        destructive=True,
        message="scrollback in $EDITOR",
    ),
    "rename_pane": Action(
        "rename_pane",
        [Call("pane.rename", {"pane_id": "$pane_id", "label": "$value"})],
        needs_input="pane name",
        message="renamed to %r",
    ),
    # -- tab actions -------------------------------------------------------
    "new_tab": Action(
        "new_tab",
        [Call("tab.create", {"workspace_id": "$workspace_id", "focus": True})],
        destructive=True,
        message="tab created",
    ),
    "close_tab": Action(
        "close_tab",
        [Call("tab.close", {"tab_id": "$tab_id"})],
        destructive=True,
        message="tab closed",
    ),
    "rename_tab": Action(
        "rename_tab",
        [Call("tab.rename", {"tab_id": "$tab_id", "label": "$value"})],
        needs_input="tab name",
        message="renamed to %r",
    ),
    "next_tab": Action(
        "next_tab",
        [LIST_TABS, FOCUS_TAB],
        safe=True,
        keep_open=True,
        runner=_run_relative_tab,
        offset=1,
    ),
    "previous_tab": Action(
        "previous_tab",
        [LIST_TABS, FOCUS_TAB],
        safe=True,
        keep_open=True,
        runner=_run_relative_tab,
        offset=-1,
    ),
    "move_tab_previous": Action(
        "move_tab_previous",
        [LIST_TABS, Call("tab.move", {"tab_id": "$tab_id", "insert_index": "$index"})],
        keep_open=True,
        runner=_run_move_tab,
        offset=-1,
    ),
    "move_tab_next": Action(
        "move_tab_next",
        [LIST_TABS, Call("tab.move", {"tab_id": "$tab_id", "insert_index": "$index"})],
        keep_open=True,
        runner=_run_move_tab,
        offset=1,
    ),
    "switch_tab": Action(
        "switch_tab",
        [LIST_TABS, FOCUS_TAB],
        safe=True,
        keep_open=True,
        runner=_run_switch_tab,
    ),
    # -- workspace actions --------------------------------------------------
    "new_workspace": Action(
        "new_workspace",
        [Call("workspace.create", {"focus": True})],
        destructive=True,
        message="workspace created",
    ),
    "close_workspace": Action(
        "close_workspace",
        [Call("workspace.close", {"workspace_id": "$workspace_id"})],
        destructive=True,
        message="workspace closed",
    ),
    "rename_workspace": Action(
        "rename_workspace",
        [Call("workspace.rename", {"workspace_id": "$workspace_id", "label": "$value"})],
        needs_input="space name",
        message="renamed to %r",
    ),
    "new_worktree": Action(
        "new_worktree",
        [Call("worktree.create", {"branch": "$value", "focus": True})],
        destructive=True,
        needs_input="branch name",
        message="worktree %r",
    ),
    "previous_workspace": Action(
        "previous_workspace",
        [LIST_WORKSPACES, FOCUS_SPACE],
        safe=True,
        keep_open=True,
        runner=_run_relative_workspace,
        offset=-1,
    ),
    "next_workspace": Action(
        "next_workspace",
        [LIST_WORKSPACES, FOCUS_SPACE],
        safe=True,
        keep_open=True,
        runner=_run_relative_workspace,
        offset=1,
    ),
    "switch_workspace": Action(
        "switch_workspace",
        [LIST_WORKSPACES, FOCUS_SPACE],
        safe=True,
        keep_open=True,
        runner=_run_switch_workspace,
    ),
    # -- session actions ----------------------------------------------------
    "reload_config": Action(
        "reload_config",
        [Call("server.reload_config", {})],
        message="config reloaded",
    ),
    "notify": Action(
        "notify",
        [Call("notification.show", {"title": "$title"})],
        needs_input="message",
        message="notified",
    ),
    "focus_agent": Action(
        "focus_agent",
        [LIST_AGENTS, FOCUS_AGENT],
        safe=True,
        needs_input="agent number",
        keep_open=True,
        runner=_run_focus_agent,
    ),
    # -- the custom layer ---------------------------------------------------
    #
    # The rows of the custom layer are the user's own commands and the
    # actions of the installed plugins. They are not keymap actions, but
    # they run through this map like everything else.
    #
    # The two that are not socket calls say so: a shell command is a local
    # process, and a popup or a pane command cannot be run from inside the
    # overlay at all.
    "invoke_plugin_action": Action(
        "invoke_plugin_action",
        [
            Call(
                "plugin.action.invoke",
                {"action_id": "$plugin_action_id", "plugin_id": "$plugin_id"},
            )
        ],
        keep_open=True,
        runner=_run_plugin_action,
    ),
    "run_shell_command": Action(
        "run_shell_command",
        [],
        keep_open=True,
        runner=_run_shell_command,
    ),
    "run_window_command": Action(
        "run_window_command",
        [],
        keep_open=True,
        runner=_run_window_command,
    ),
    "run_tui": Action(
        RUN_TUI,
        [],
        keep_open=True,
        runner=_run_tui,
    ),
    "run_tui_split": Action(
        RUN_TUI_SPLIT,
        [
            Call(
                "pane.split",
                {"direction": "right", "target_pane_id": "$pane_id", "cwd": "$cwd", "focus": True},
            ),
            Call("pane.send_text", {"pane_id": "$new_pane", "text": "$text"}),
        ],
        runner=_run_tui_split,
    ),
}

# The names of the actions the custom layer runs. The custom layer's rows
# are built at runtime, and they name the action they run.
PLUGIN_ACTION = "invoke_plugin_action"
SHELL_COMMAND = "run_shell_command"
WINDOW_COMMAND = "run_window_command"

# The runners that are not Herdr actions.
#
# They are what the custom layer runs: a plugin's action, a shell command
# and a window command. None of them is one of Herdr's own actions -- they
# are local processes and a plugin invocation -- so they are not part of
# the public set that `make explain` counts, and they are listed apart.
INTERNAL_ACTIONS = (PLUGIN_ACTION, SHELL_COMMAND, WINDOW_COMMAND, RUN_TUI, RUN_TUI_SPLIT)

# The functions the overlay runs, one per action. They are thin: the method
# and the parameters come from the declaration above.
EXECUTORS = {name: _executor(action) for name, action in ACTIONS.items()}


def public_executors():
    """The executors that are Herdr's own actions.

    Everything but the internal runners: the count in `make explain` is the
    number of Herdr actions the overlay can reach, and a local shell
    command is not one of them.
    """
    return {
        name: executor
        for name, executor in EXECUTORS.items()
        if name not in INTERNAL_ACTIONS
    }

# Actions that ask the user for a value before running.
NEEDS_INPUT = {
    name: action.needs_input for name, action in ACTIONS.items() if action.needs_input
}
