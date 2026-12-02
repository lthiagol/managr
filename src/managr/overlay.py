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

import os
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
from . import flags as flags_mod
from . import navigatr as navigatr_mod
from . import tree as tree_mod
from . import tuipopup
from . import visuals as visuals_mod
from .chrome import ChromeMixin
from .keyread import (  # noqa: F401
    CONTROL_KEYS,
    CSI_BYTES,
    CSI_FINALS,
    CSI_TILDE,
    CTRL_U,
    ESC_BYTES,
    ESC_TIMEOUT,
    SCROLL_KEYS,
    Key,
    KeyReader,
    csi_final,
    decode,
    decode_sequence,
)
from .layerview import LayerMixin
from .navview import NavigatrMixin
from .render import RenderMixin
from .rows import RowsMixin
from .screen import (  # noqa: F401
    AGENTS_HINT,
    AGENTS_TITLE,
    CELL_GAP,
    DEFAULT_BRANCH,
    DEFAULT_COLLAPSED,
    DETAIL_ROWS,
    FILTER_KEY,
    FOLD_KEYS,
    FRAME_BOTTOM_LEFT,
    FRAME_BOTTOM_RIGHT,
    FRAME_HORIZONTAL,
    FRAME_ROWS,
    FRAME_TOP_LEFT,
    FRAME_TOP_RIGHT,
    FRAME_VERTICAL,
    HIDE_CURSOR,
    HINT_PHRASE,
    IDLE_CHECK_SECONDS,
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
    STATUS_WORD_WIDTH,
    TREE_LABEL_FLOOR,
    _first_that_fits,
    _fit_hint,
    _pad_cell,
    _root_section,
)


# The overlay is one object with one state; its methods are split across
# mixins by responsibility, each in a module of its own.
class Overlay(RenderMixin, NavigatrMixin, RowsMixin, ChromeMixin, LayerMixin):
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
