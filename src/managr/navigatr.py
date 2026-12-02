"""The session navigatr: the places and the agents of the running session.

The overlay's layers map keys to actions. The navigatr is something else: a
list of destinations with a cursor on it. A layer answers "press this to do
that"; the navigatr answers "this is where you are, and this is where you
could go".

**There are two of them.** The *places* navigatr is the tree: the spaces,
the tabs and the panes. The *agents* navigatr is a flat list of every agent
in the session, the ones that need attention first. Both are lists of
destinations with a cursor on them, so they share the keys, the footer and
the filter, and the overlay keeps one navigatr state and asks it which kind
it is.

**The agent is folded into the pane that hosts it.** The tree is three
levels deep, not four: the agent's name is the pane row's description and
the agent's status is the pane row's status. `agent.focus` and `pane.focus`
land on the same pane -- the agent's pane is the pane that hosts it -- so
folding the agent away loses nothing, and the agent navigatr is where an
agent that wants attention is found.

**It lives inside our own overlay, not in another plugin's popup.** A popup
is a singleton session resource in Herdr: only one can be open, and a second
one fails with `ui_busy`. Our overlay already holds the one popup, so
opening somebody else's navigatr from inside it cannot work.

The data comes from the live session over the socket API, in one call:
`session.snapshot`, which holds the spaces, tabs, panes and agents at one
moment. A server that predates it gets the four list calls instead. The tree is
spaces -> tabs -> panes, and the agent of a pane is folded into the pane's
row.

**The data is fetched when the navigatr is opened, not on every render.**
A render happens on every keystroke, and a socket round trip per keystroke
would make the overlay feel like it is lagging. Re-entering the navigatr
fetches it again, so the tree is never staler than the last visit.
"""

import os
from dataclasses import dataclass, field

from . import actions as actions_mod
from .client import HerdrError, failure, listing, safe_call

# The kinds of row in the tree. Each row's socket call is declared in the
# action map (`actions.FOCUS_*`), and the parameter names are checked there
# against the live server: a call with the wrong name is accepted and
# ignored, so the map is the one place they are written down.
WORKSPACE = "workspace"
TAB = "tab"
PANE = "pane"
AGENT = "agent"

# The two navigatrs. The value is what `Navigatr.kind` says, and the
# overlay asks it which of the two it is drawing.
#
# PLACES is the tree, AGENTS is the flat list. The row kind of an agent is
# AGENT -- one letter apart, and a different thing.
PLACES = "places"
AGENTS = "agents"

# Herdr reports five agent states -- idle, working, blocked, done and
# unknown -- and the plugin's glyph vocabulary names all of them. A state
# the vocabulary does not name is drawn as `unknown`, which is what the
# herdr-navigator does too.
#
# The needles are matched inside the status text, because Herdr reports
# things like "blocked" and "needs_attention".
#
# **The order of the categories is the attention order.** A blocked agent
# wants the user now, a working one is busy, a done one is finished, an
# idle one is waiting for something, and an unknown one says nothing. The
# agents navigatr is sorted by it, so the rows that want attention are at
# the top.
STATUS_CATEGORIES = (
    ("blocked", ("block", "attention", "error", "fail", "request", "wait")),
    ("working", ("working", "running", "busy")),
    ("done", ("done", "complete")),
    ("idle", ("idle",)),
)

# The attention order, with the fallback at the end. This is what the
# agents list is sorted by.
ATTENTION_ORDER = ("blocked", "working", "done", "idle", "unknown")


def status_category(status):
    """The vocabulary entry for a status string.

    One of blocked, working, done, idle or unknown. The order of the
    categories is the attention order, so the first one that matches wins.
    """
    text = (status or "").lower()
    for category, needles in STATUS_CATEGORIES:
        if any(needle in text for needle in needles):
            return category
    return "unknown"


def attention_rank(status):
    """How urgent a status is: 0 is the most urgent."""
    category = status_category(status)
    try:
        return ATTENTION_ORDER.index(category)
    except ValueError:  # pragma: no cover - the fallback is in the order
        return len(ATTENTION_ORDER)


@dataclass
class Row:
    """One row of a navigatr.

    `depth` is how deep the row sits: in the places tree a space is 0, a
    tab 1 and a pane 2. `is_last` says whether the row is the last of its
    siblings, and `ancestors_last` says the same for each of its ancestors
    -- that is what draws the tree. `search` is the whole text of the row:
    the names of the spaces, tabs, panes and agents above it, plus its own.
    The filter matches against that, so a query finds a pane by the name of
    the space it is in.

    `desc` is what the row holds -- the counts of a space or a tab, the
    agent of a pane, the place of an agent.
    """

    kind: str
    label: str
    method: str = ""
    params: dict = field(default_factory=dict)
    depth: int = 0
    is_last: bool = True
    ancestors_last: tuple = ()
    current: bool = False
    status: str = ""
    search: str = ""
    desc: str = ""
    # Where this row is, as a path: the space, the tab and the row's own
    # name. It is the detail region at the bottom of the panel, and it is
    # the full name -- the row itself is cut to fit.
    path: str = ""
    # The directory the row's pane is in. The row does not show it; there
    # is no room for it there.
    cwd: str = ""
    # How many agents under a space or a tab are in each state, in the
    # attention order: (("blocked", 2), ("idle", 1)). It is what a space
    # row says on the right -- "what needs me in there" -- and the counts of
    # tabs and panes (`desc`) move to the detail region.
    tally: tuple = ()
    # A tab that is the only child of its space, and the panes under it.
    # The tab row says nothing its space does not (a lone tab is mostly
    # named "1"), so the view hides it and draws its panes one level up.
    # It is shown while rearranging, where a tab is a drop target.
    lone: bool = False
    # A tab with one pane, and that pane: the tab row goes where its pane
    # goes, so the view draws them as one row, the pane's, named after both.
    # Like the lone tab, it is shown while rearranging.
    single: bool = False
    # The name of the tab a `single` pane stands in for.
    tab_label: str = ""


@dataclass
class Navigatr:
    """The navigatr's state: the rows, the cursor on them, and the error."""

    rows: list = field(default_factory=list)
    cursor: int = 0
    error: str = ""
    # Which navigatr this is: the tree of places, or the list of agents.
    kind: str = PLACES
    # What the list holds, in one line. It goes in the header, on the
    # right, the way Herdr's own navigation surface counts its terminals.
    summary: str = ""


def _focus(call, target):
    """The method a row is focused with, and its parameters.

    Both come from the action map, with the row's id in the placeholder: the
    navigatr does not spell out a parameter name of its own.
    """
    return call.method, actions_mod.resolve(call.params, None, None, {"target": target})


def _label(entry, id_key):
    """What a space or a tab is called: its label, else its id, else "?"."""
    return str(entry.get("label") or _id(entry, id_key) or "?")


def _id(entry, key):
    """The id in `entry`, as a string.

    The ids are compared with each other -- a pane's tab against the tab's
    own id -- so they have to be in one form. An entry without the id has
    the empty one, which matches no tab.
    """
    return str(entry.get(key) or "")


def _pane_label(pane):
    """What a pane is called: its label, its title, its directory, its id.

    Herdr does not give a pane a name of its own, so the title of its
    terminal is the closest thing to one, and the directory is the next.
    """
    for key in ("label", "terminal_title_stripped"):
        value = pane.get(key)
        if value:
            return str(value)
    cwd = pane.get("cwd") or ""
    if cwd:
        return os.path.basename(cwd.rstrip("/")) or cwd
    return str(pane.get("pane_id") or "pane")


def _agent_label(agent):
    """What an agent is called: its name, or the kind of agent it is.

    Herdr reports the agent's name in `agent`, and `name` is the other
    field it may use for it. An agent with neither is called "agent": a row
    that says nothing is a row the user cannot read.
    """
    for key in ("agent", "name"):
        value = agent.get(key)
        if value:
            return str(value)
    return "agent"


def _plural(count, word):
    """`count` of `word`: "1 tab", "2 tabs", "0 panes".

    A count of zero is still said: a row that says nothing is a row the
    user cannot read.
    """
    return "%d %s%s" % (count, word, "" if count == 1 else "s")


def _counts(*pairs):
    """What a row holds, as one string: "2 tabs · 3 panes · 1 agent"."""
    return " · ".join(_plural(count, word) for count, word in pairs)


def _tally(statuses):
    """The agents' states, counted, in the attention order."""
    counts = {}
    for status in statuses:
        category = status_category(status)
        counts[category] = counts.get(category, 0) + 1
    return tuple(
        (category, counts[category])
        for category in ATTENTION_ORDER
        if counts.get(category)
    )


def _pane_row(
    pane,
    agents_by_pane,
    depth,
    is_last,
    ancestors_last,
    search_prefix,
    path_prefix="",
):
    """A pane's row, with the agent in it folded into the row.

    `depth` is how deep the pane sits, `is_last` whether it is the last of
    its siblings and `ancestors_last` the same for each of its ancestors.
    `search_prefix` is what the filter matches the row against, before the
    pane's own name, and `path_prefix` is the same path written for a
    person to read: "space / tab".

    Returns (row, agents): the number of agents folded into the row is
    counted by the space and the tab above it.
    """
    pane_id = _id(pane, "pane_id")
    pane_label = _pane_label(pane)

    names = []
    status = ""
    for agent in agents_by_pane.get(pane_id, []):
        names.append(_agent_label(agent))
        if not status:
            status = str(agent.get("agent_status") or "")
    if not names:
        # The pane may report an agent that the agent list does not hold: the
        # server's own view, even within one snapshot. The agent is still
        # there, and "nothing is dropped" still holds.
        name = str(pane.get("agent") or "")
        if name:
            names.append(name)
            status = str(pane.get("agent_status") or "")

    method, params = _focus(actions_mod.FOCUS_PANE, pane_id)
    row = Row(
        kind=PANE,
        label=pane_label,
        method=method,
        params=params,
        depth=depth,
        is_last=is_last,
        ancestors_last=ancestors_last,
        current=bool(pane.get("focused")),
        status=status,
        desc=", ".join(names),
    )
    # The filter finds the pane by its own title *and* by the agent in it:
    # the agent is on the row, so it has to be in the row's text.
    row.search = "%s %s %s" % (search_prefix, pane_label, " ".join(names))
    # The path of the row, with the pane's own name at the end: the
    # detail region shows it in full, and the row cannot.
    row.path = "%s / %s" % (path_prefix, pane_label) if path_prefix else pane_label
    row.cwd = str(pane.get("cwd") or pane.get("foreground_cwd") or "")
    return row, len(names)


def _tab_rows(
    tabs, panes_by_tab, agents_by_pane, *, depth, last, space_label, lone=False
):
    """The tabs of one space, each with its panes under it.

    The tabs of a space and the orphan tabs are the same rows, and they
    differ only in where they sit: `depth` is the tab's own depth and its
    panes sit one deeper, `last` is the index of the last child -- the tabs
    and the loose panes of a space are its children together, so the flag
    is decided over both. `space_label` is "" for an orphan tab, whose space
    is gone. `lone` marks a tab that is the only
    child of its space, and its panes: the view draws them one level up.

    Returns (rows, panes, statuses): the rows in order, how many panes they
    hold, and the status of every agent in them, one per agent.
    """
    rows = []
    panes = 0
    statuses = []
    for index, tab in enumerate(tabs):
        tab_id = _id(tab, "tab_id")
        tab_label = _label(tab, "tab_id")
        tab_last = index == last
        tab_panes = panes_by_tab.get(tab_id, [])
        # What the filter matches a row against, and the path a person reads:
        # the space above the tab and then the tab -- without the space when
        # there is none.
        words = [part for part in (space_label, tab_label) if part]
        prefix = " ".join(words)
        path = " / ".join(words)

        pane_rows = []
        tab_statuses = []
        for pane_index, pane in enumerate(tab_panes):
            pane_row, folded = _pane_row(
                pane,
                agents_by_pane,
                depth=depth + 1,
                is_last=pane_index == len(tab_panes) - 1,
                ancestors_last=(tab_last,),
                search_prefix=prefix,
                path_prefix=path,
            )
            tab_statuses.extend([pane_row.status] * folded)
            pane_row.lone = lone
            if not lone and len(tab_panes) == 1:
                pane_row.single = True
                pane_row.tab_label = tab_label
            pane_rows.append(pane_row)

        method, params = _focus(actions_mod.FOCUS_TAB, tab_id)
        tab_row = Row(
            kind=TAB,
            label=tab_label,
            method=method,
            params=params,
            depth=depth,
            is_last=tab_last,
            current=bool(tab.get("focused")),
            # The tab's own status: the aggregate Herdr reports for it.
            status=str(tab.get("agent_status") or ""),
            desc=_counts((len(tab_panes), "pane"), (len(tab_statuses), "agent")),
            tally=_tally(tab_statuses),
            # A lone tab with no pane is the only row naming that place, so
            # it is drawn: nothing is dropped.
            lone=lone and bool(tab_panes),
            single=not lone and len(tab_panes) == 1,
        )
        tab_row.search = prefix
        tab_row.path = path
        rows.append(tab_row)
        rows.extend(pane_rows)

        panes += len(tab_panes)
        statuses.extend(tab_statuses)
    return rows, panes, statuses


def build(workspaces, tabs, panes, agents):
    """The places navigatr's rows, from the four lists of the session.

    The tree is spaces -> tabs -> panes, and the agent of a pane is folded
    into the pane's row.

    **Every row says what is inside it.** A space says how many tabs, panes
    and agents it holds, a tab says how many panes and agents, and a pane
    says which agent is in it. The counts are computed from the four lists
    the plugin already has, not from Herdr's own `tab_count` and `pane_count`
    fields: the rows drawn and the counts must agree, and the session can
    change between two reads of it.

    **Nothing is dropped.** A row that is not shown is a place the user
    cannot go, and the session can change between two reads of it. So:

    - a pane whose tab Herdr did not list is put under its space, with the
      tabs -- a tab closed in between leaves its pane loose;
    - a tab whose space Herdr did not list is put at the top level, with
      no space above it, because the user may have closed that space a
      moment ago;
    - a pane whose space *and* tab were both gone is put at the top level
      too.
    """
    rows = []

    tabs_by_space = {}
    for tab in tabs:
        tabs_by_space.setdefault(_id(tab, "workspace_id"), []).append(tab)
    panes_by_tab = {}
    for pane in panes:
        panes_by_tab.setdefault(_id(pane, "tab_id"), []).append(pane)
    agents_by_pane = {}
    for agent in agents:
        agents_by_pane.setdefault(_id(agent, "pane_id"), []).append(agent)

    # The id of EVERY tab the server listed, in every space.
    #
    # A pane belongs to the tab it names, wherever that tab lives. So a
    # pane whose space and tab disagree -- a pane that says it is in
    # space A but names a tab of space B -- is drawn under space B, with
    # that tab, and NOT again as a loose pane of space A. Drawing it
    # twice put the same destination in the tree twice and counted it in
    # two spaces, and a tree that shows a place twice is a tree the user
    # cannot trust.
    every_tab_id = set(_id(tab, "tab_id") for tab in tabs)

    for space in workspaces:
        space_id = _id(space, "workspace_id")
        space_label = _label(space, "workspace_id")

        space_tabs = tabs_by_space.get(space_id, [])

        # A pane whose tab Herdr did not list. It is put under its space
        # rather than dropped: a row that is not shown is a place the user
        # cannot go.
        loose = [
            pane
            for pane in panes
            if _id(pane, "workspace_id") == space_id
            and _id(pane, "tab_id") not in every_tab_id
        ]

        # The children of the space are the tabs *and* the loose panes, so
        # the last-child flag is decided over both of them. Deciding it
        # over the tabs alone drew two last children under one space: the
        # last tab and the last loose pane both claimed to be the end of
        # the branch.
        children = len(space_tabs) + len(loose)

        space_panes = 0
        space_statuses = []
        # The rows under the space. The space's own row comes first, so
        # they are collected and added after it.
        under = []

        tab_rows, tab_pane_count, tab_statuses = _tab_rows(
            space_tabs,
            panes_by_tab,
            agents_by_pane,
            depth=1,
            last=children - 1,
            space_label=space_label,
            lone=len(space_tabs) == 1 and not loose,
        )
        under.extend(tab_rows)
        space_panes += tab_pane_count
        space_statuses.extend(tab_statuses)

        for index, pane in enumerate(loose):
            pane_row, folded = _pane_row(
                pane,
                agents_by_pane,
                depth=1,
                # The loose panes come after the tabs, so their place in
                # the branch is after them too.
                is_last=len(space_tabs) + index == children - 1,
                ancestors_last=(),
                search_prefix=space_label,
                path_prefix=space_label,
            )
            under.append(pane_row)
            space_panes += 1
            space_statuses.extend([pane_row.status] * folded)

        method, params = _focus(actions_mod.FOCUS_SPACE, space_id)
        space_row = Row(
            kind=WORKSPACE,
            label=space_label,
            method=method,
            params=params,
            depth=0,
            current=bool(space.get("focused")),
            # The space's own status: the aggregate Herdr reports for it.
            status=str(space.get("agent_status") or ""),
            desc=_counts(
                (len(space_tabs), "tab"),
                (space_panes, "pane"),
                (len(space_statuses), "agent"),
            ),
            tally=_tally(space_statuses),
        )
        space_row.search = space_label
        space_row.path = space_label
        rows.append(space_row)
        rows.extend(under)

    # The spaces that are gone. A tab whose space Herdr did not list is
    # still a place the user can go -- the user may have closed that
    # space a moment ago -- so it is kept, at the top level with no space
    # above it, rather than dropped.
    listed_space_ids = set(_id(space, "workspace_id") for space in workspaces)
    listed_tab_ids = set(_id(tab, "tab_id") for tab in tabs)
    orphan_tabs = [
        tab for tab in tabs if _id(tab, "workspace_id") not in listed_space_ids
    ]
    orphan_panes = [
        pane
        for pane in panes
        if _id(pane, "workspace_id") not in listed_space_ids
        and _id(pane, "tab_id") not in listed_tab_ids
    ]
    orphans = len(orphan_tabs) + len(orphan_panes)

    # A tab whose space is gone is the only row that names that place, and
    # a place the user cannot go to is a place that is dropped.
    orphan_rows, _panes, _statuses = _tab_rows(
        orphan_tabs,
        panes_by_tab,
        agents_by_pane,
        depth=0,
        last=orphans - 1,
        space_label="",
    )
    rows.extend(orphan_rows)

    for index, pane in enumerate(orphan_panes):
        pane_row, _folded = _pane_row(
            pane,
            agents_by_pane,
            depth=0,
            is_last=len(orphan_tabs) + index == orphans - 1,
            ancestors_last=(),
            search_prefix="",
            path_prefix="",
        )
        rows.append(pane_row)

    return rows


def build_agents(workspaces, tabs, panes, agents):
    """The agents navigatr's rows: every agent in the session.

    A flat list: no tree, no indentation, no branch markers. Every row is
    an agent, so the row says which agent it is, what state it is in, and
    where it is.

    **The rows are sorted by attention.** A blocked agent wants the user
    now, so it is at the top; then the working ones, the done ones, the
    idle ones and the unknown ones. Within one level the order is the
    space's label, then the tab's label, then the agent's name, so the
    list does not shuffle itself between two renders of the same session.

    **Nothing is dropped.** A space or a tab that is not in the lists any
    more is shown as "?", and an agent whose pane is not in the list still
    has a row: `agent.focus` takes the pane id, so the row's target is the
    agent's own pane.
    """
    space_labels = {}
    for space in workspaces:
        space_labels[_id(space, "workspace_id")] = _label(space, "workspace_id")
    tab_labels = {}
    for tab in tabs:
        tab_labels[_id(tab, "tab_id")] = _label(tab, "tab_id")
    panes_by_id = {}
    for pane in panes:
        panes_by_id[_id(pane, "pane_id")] = pane

    ordered = []
    for agent in agents:
        pane_id = _id(agent, "pane_id")
        pane = panes_by_id.get(pane_id, {})
        # The agent says which space and tab it is in. The pane says so
        # too, and one of the two lists may be the one that is behind.
        space_id = _id(agent, "workspace_id") or _id(pane, "workspace_id")
        tab_id = _id(agent, "tab_id") or _id(pane, "tab_id")
        space_label = space_labels.get(space_id, "?")
        tab_label = tab_labels.get(tab_id, "?")
        label = _agent_label(agent)
        status = str(agent.get("agent_status") or "")

        # `agent.focus` takes the agent's pane: the agent is in a pane, and
        # that is what can be focused.
        method, params = _focus(actions_mod.FOCUS_AGENT, pane_id)
        row = Row(
            kind=AGENT,
            label=label,
            method=method,
            params=params,
            depth=0,
            current=bool(agent.get("focused")),
            status=status,
            desc="%s › %s" % (space_label, tab_label),
        )
        row.search = "%s %s %s %s" % (
            label,
            space_label,
            tab_label,
            str(agent.get("terminal_title_stripped") or ""),
        )
        # The path of the row, and the directory the agent works in. The
        # row itself shows the location and is cut to fit; these are the
        # whole of it.
        row.path = "%s / %s / %s" % (space_label, tab_label, label)
        row.cwd = str(
            agent.get("cwd")
            or agent.get("foreground_cwd")
            or pane.get("cwd")
            or pane.get("foreground_cwd")
            or ""
        )
        ordered.append(
            ((attention_rank(status), space_label, tab_label, label), row)
        )

    ordered.sort(key=lambda pair: pair[0])
    return [row for _key, row in ordered]


def summary(rows, kind=PLACES):
    """What the list holds, in one line: the count in the header.

    Herdr's own navigation surface says how many terminals it is showing,
    on the right of its header, and it is the cheapest thing in the window
    to be useful: it tells you how much you are looking at before you
    start looking at it.
    """
    if kind == AGENTS:
        total = len(rows)
        blocked = sum(1 for row in rows if status_category(row.status) == "blocked")
        if total and blocked:
            return "%d agents · %d blocked" % (total, blocked)
        return "%d agents" % total
    spaces = sum(1 for row in rows if row.kind == WORKSPACE)
    panes = sum(1 for row in rows if row.kind == PANE)
    return "%d spaces · %d panes" % (spaces, panes)


def _predates_snapshot(exc):
    """True when Herdr does not know `session.snapshot`: the read is the four lists.

    The recorded schema does not list Herdr's error codes, so this matches the
    code Herdr would give an unknown method and, failing that, a message that
    says the method is unknown and names the snapshot. Any other error is a
    failure of the read itself, and is reported as one.
    """
    if not isinstance(exc, HerdrError):
        return False
    code = str(exc.code).lower()
    unknown = ("unknown_method", "unsupported_method", "method_not_found")
    if any(word in code for word in unknown):
        return True
    message = str(exc.message).lower()
    return "snapshot" in message and ("unknown" in message or "unsupported" in message)


def _read_lists(client):
    """The four lists of the session, or (None, the error) when the read fails.

    One `session.snapshot` call gives all four at one moment, so within one
    view the rows and the counts agree; each view reads again when shown. A server that predates the method gets the
    four list calls instead, and they can fail one at a time.

    It never raises. A read can fail: the socket can be gone, or the server
    busy, and the caller decides what to say about it.
    """
    try:
        result = client.call(
            actions_mod.SNAPSHOT.method,
            actions_mod.resolve(actions_mod.SNAPSHOT.params),
        )
    except Exception as exc:  # noqa: BLE001 - an overlay must not die
        if not _predates_snapshot(exc):
            return None, failure(exc, "cannot read the session")
        return _read_four_lists(client)
    snapshot = None
    if isinstance(result, dict):
        snapshot = result.get(actions_mod.SNAPSHOT.result_key)
    return [
        listing(snapshot, actions_mod.LIST_WORKSPACES.result_key),
        listing(snapshot, actions_mod.LIST_ALL_TABS.result_key),
        listing(snapshot, actions_mod.LIST_PANES.result_key),
        listing(snapshot, actions_mod.LIST_AGENTS.result_key),
    ], ""


def _read_four_lists(client):
    """The four list calls, one after the other: the read before the snapshot."""
    lists = []
    for call in (
        actions_mod.LIST_WORKSPACES,
        actions_mod.LIST_ALL_TABS,
        actions_mod.LIST_PANES,
        actions_mod.LIST_AGENTS,
    ):
        result, error = safe_call(
            client,
            call.method,
            actions_mod.resolve(call.params),
            "cannot read the session",
        )
        if error:
            return None, error
        lists.append(listing(result, call.result_key))
    return lists, ""


def fetch(client, kind=PLACES):
    """The navigatr, with the live session in it. It never raises.

    A list call can fail: the socket can be gone, or the server busy. The
    navigatr says so and stays usable -- the overlay has to keep working,
    because the user still has to be able to press Escape.
    """
    lists, error = _read_lists(client)
    if error:
        return Navigatr([], error=error, kind=kind)
    workspaces, tabs, panes, agents = lists
    if kind == AGENTS:
        rows = build_agents(workspaces, tabs, panes, agents)
        return Navigatr(rows, kind=AGENTS, summary=summary(rows, AGENTS))
    rows = build(workspaces, tabs, panes, agents)
    return Navigatr(rows, kind=PLACES, summary=summary(rows, PLACES))


@dataclass
class Overview:
    """What the root says about the session, read each time the root is shown.

    `place` is the names of the space, the tab and the pane that has the
    focus, or () when that pane is not in the session. `attention` is one
    (category, count) for each category that has an agent in it, in attention
    order. `places` and `agents` are the summaries the two go-to rows carry.
    All of it is empty when the session cannot be read.
    """

    place: tuple = ()
    attention: tuple = ()
    places: str = ""
    agents: str = ""


def overview(client, pane_id=""):
    """What the root says about the session. It never raises.

    The root reads the same four lists the navigatrs do. The counts are taken
    from those lists the way the navigatrs take theirs -- the places from the
    tree that `build` makes, the agents from the list itself -- so the root
    and the navigatr it opens agree.
    """
    lists, error = _read_lists(client)
    if error:
        return Overview()
    workspaces, tabs, panes, agents = lists

    tree = build(workspaces, tabs, panes, agents)
    spaces = sum(1 for row in tree if row.kind == WORKSPACE)
    tab_count = sum(1 for row in tree if row.kind == TAB)
    pane_count = sum(1 for row in tree if row.kind == PANE)

    attention = _tally(str(agent.get("agent_status") or "") for agent in agents)

    place = ()
    if pane_id:
        space_names = dict(
            (_id(space, "workspace_id"), _label(space, "workspace_id"))
            for space in workspaces
        )
        tab_names = dict((_id(tab, "tab_id"), _label(tab, "tab_id")) for tab in tabs)
        for pane in panes:
            if _id(pane, "pane_id") == pane_id:
                place = (
                    space_names.get(_id(pane, "workspace_id"), "?"),
                    tab_names.get(_id(pane, "tab_id"), "?"),
                    _pane_label(pane),
                )
                break

    return Overview(
        place=place,
        attention=attention,
        places=_counts((spaces, "space"), (tab_count, "tab"), (pane_count, "pane")),
        agents=" · ".join(
            "%d %s" % (count, category) for category, count in attention
        ),
    )


def jump(client, row):
    """Go to the row's target. Returns (ok, message).

    A target that has gone away -- a pane closed while the navigatr was
    open -- is reported, not raised: the user has to be told that the place
    they picked is not there any more.
    """
    if not row.method:
        return False, "there is nothing to go to"
    _result, error = safe_call(client, row.method, dict(row.params), "cannot go there")
    if error:
        return False, error
    return True, row.label


# -- the rearranging ---------------------------------------------------------
#
# The two moves the session can do that are not a jump.
#
# **A tab stays in its space.** Herdr's `tab.move` takes an `insert_index`
# and nothing else: the index is counted within the tab's own space, and
# there is no call that moves a tab into another space. The `tab.moved`
# event says so as well -- it carries "the updated ordered `tabs` list for
# that workspace". So a tab can be reordered inside its space and nowhere
# else, and the plugin says that instead of pretending.
#
# **A pane goes anywhere.** `pane.move` takes a destination: an existing
# tab, a new tab in a space, or a new space. A pane that crosses a
# workspace keeps its process alive; Herdr gives it a new public id on the
# other side.

# The two ways a pane can be split into a tab it is dropped into. Defined in
# actions (the $split placeholder checks against the same list).
SPLIT_DIRECTIONS = actions_mod.SPLIT_DIRECTIONS


def tab_order(rows):
    """Where each tab sits among the tabs of its own space.

    The tree is built from `tab.list` in the order Herdr returned the tabs,
    so the tabs under a space are in that space's order -- which is the
    order `tab.move` moves a tab within.

    A tab whose space is gone is not in here: it has no space of its own,
    and there is nowhere to move it to.
    """
    order = {}
    space = ""
    counts = {}
    for row in rows:
        if row.depth == 0:
            # A top-level row is a space, or a tab whose space is gone.
            space = row.params.get("workspace_id", "") if row.kind == WORKSPACE else ""
            continue
        if row.kind != TAB:
            continue
        index = counts.get(space, 0)
        counts[space] = index + 1
        order[row.params.get("tab_id", "")] = (space, index)
    return order


def move_tab(client, carried, target, rows):
    """Move the carried tab to the target tab's place. Returns (ok, message).

    The two tabs have to be in the same space: that is the one thing
    `tab.move` can do.
    """
    order = tab_order(rows)
    carried_id = carried.params.get("tab_id", "")
    target_id = target.params.get("tab_id", "")
    if carried_id not in order or target_id not in order:
        return False, "that tab has no space of its own"
    carried_space, carried_index = order[carried_id]
    target_space, target_index = order[target_id]
    if carried_space != target_space:
        return False, "a tab stays in the space it is in"
    if carried_id == target_id:
        return False, "that is the same tab"

    # The index Herdr wants is the place BEFORE the tab at that index, and
    # it counts the moved tab as still sitting in the list. So the index
    # that puts the carried tab where the target tab is is the target's
    # own index, or one more when the carried tab is in front of it --
    # otherwise the moved tab would land one place short.
    #
    # Measured against a live server, not read off the docs: `tab.move`
    # with `insert_index = 3` on a four-tab space put the tab third, not
    # fourth, and `insert_index` equal to the number of tabs was the way
    # to put one last.
    insert_index = target_index if target_index <= carried_index else target_index + 1

    move = actions_mod.MOVE_TAB
    params = actions_mod.resolve(
        move.params, None, None, {"target": carried_id, "index": insert_index}
    )
    _result, error = safe_call(client, move.method, params, "cannot move the tab")
    if error:
        return False, error
    return True, carried.label


def move_pane(client, carried, target, split="right"):
    """Move the carried pane to the target. Returns (ok, message).

    A tab is the place a pane goes: the pane is split into it. A space is
    the place a pane starts again: it gets a tab of its own there.
    """
    pane_id = carried.params.get("pane_id", "")
    if not pane_id:
        return False, "there is nothing to move"
    if target.kind == TAB:
        move = actions_mod.MOVE_PANE
        computed = {
            "target": pane_id,
            "tab": target.params.get("tab_id", ""),
            "split": split,
        }
    elif target.kind == WORKSPACE:
        move = actions_mod.MOVE_PANE_TO_SPACE
        computed = {
            "target": pane_id,
            "space": target.params.get("workspace_id", ""),
            "label": carried.label,
        }
    else:
        return False, "drop it on a tab"

    params = actions_mod.resolve(move.params, None, None, computed)
    result, error = safe_call(client, move.method, params, "cannot move the pane")
    if error:
        return False, error

    # Herdr answers with what it did, and it says no for a move it did not
    # make. A pane that is already in the target tab, or a zoomed tab, is
    # refused -- and the user is told which.
    if isinstance(result, dict) and not result.get("changed", True):
        reason = str(result.get("reason") or "the server refused it")
        if reason == "same_tab":
            return False, "it is already in that tab"
        if reason == "zoomed_tab":
            return False, "that tab is zoomed"
        return False, "the pane was not moved: %s" % reason
    return True, carried.label
