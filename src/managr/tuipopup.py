"""Each bundled TUI in a popup of its own, titled with its own name.

A popup's border title is its manifest pane's `title`, so lazygit, btop, yazi,
hunk and lazydocker each have a `[[panes]]` entry. The overlay is itself the popup, and a
second popup is refused with `ui_busy`, so the pane cannot be opened from the
overlay: the overlay closes, and a detached `launch` process opens the pane
once the slot is free. The pane's command runs with the plugin root as its
working directory, so the directory the tool starts in travels in the
environment (`plugin.pane.open` takes `env`), not in `cwd`: a `cwd` that
moved the command's directory would break the relative `bin/managr`.

Any other entry (a user's `[[tui]]`, or a bundled one whose command the user
changed) opens in the one generic pane, `tui-custom`, titled "Tool": the
manifest cannot name a pane per user entry. Its argv travels in the
environment too, JSON-encoded, because `plugin.pane.open` takes no args.
"""

import json
import os
import subprocess
import sys
import time

from . import client as client_mod

# The tool's name -> its manifest pane id.
PANES = {
    "lazygit": "tui-lazygit",
    "btop": "tui-btop",
    "yazi": "tui-yazi",
    "hunk": "tui-hunk",
    "lazydocker": "tui-lazydocker",
}

# The command each bundled tool runs in its pane. hunk needs its subcommand:
# its pane runs `hunk diff`, so an entry is the bundled one only with this command.
COMMANDS = {
    "lazygit": ("lazygit",),
    "btop": ("btop",),
    "yazi": ("yazi",),
    "hunk": ("hunk", "diff"),
    "lazydocker": ("lazydocker",),
}

# The pane every other entry opens in.
CUSTOM_PANE = "tui-custom"

START_DIR_ENV = "MANAGR_START_DIR"
# The custom pane's argv, a JSON list of strings.
ARGV_ENV = "MANAGR_TUI_ARGV"

_BIN = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "bin",
    "managr",
)


def pane_for(entry):
    """The manifest pane that runs this entry, or "" when it has no command.

    A bundled program unchanged has its own titled pane. Anything else (a
    user's entry, or a bundled one whose command was changed: the titled
    pane's command is fixed in the manifest) runs in the custom pane, with
    its argv passed along.
    """
    if entry is None or not entry.command:
        return ""
    if entry.name in PANES and tuple(entry.command) == COMMANDS[entry.name]:
        return PANES[entry.name]
    return CUSTOM_PANE


def spawn_launcher(name, cwd, argv=None):
    """Start the detached process that opens the pane. False when it cannot.

    It outlives the overlay on purpose: the overlay has to be gone first.
    With `argv`, the custom pane runs it; without, `name`'s own pane.
    """
    command = [sys.executable, _BIN, "launch", name, cwd]
    if argv is not None:
        command += ["--argv", json.dumps(list(argv))]
    try:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        return False
    return True


def open_pane(client, plugin_id, name, cwd, attempts=50, delay=0.1, argv=None):
    """Open the tool's pane, waiting for the overlay's popup to close.

    With `argv`, the custom pane, told what to run; without, `name`'s own.
    `ui_busy` means the overlay is still there; any other error is final.
    Returns "" when the pane opened, else why it did not.
    """
    env = {START_DIR_ENV: cwd}
    if argv is None:
        entrypoint = PANES[name]
    else:
        entrypoint = CUSTOM_PANE
        env[ARGV_ENV] = json.dumps(list(argv))
    params = {
        "plugin_id": plugin_id,
        "entrypoint": entrypoint,
        "placement": "popup",
        "focus": True,
        "env": env,
    }
    error = "ui_busy: the popup never freed up"
    for attempt in range(attempts):
        try:
            client.call("plugin.pane.open", params)
            return ""
        except client_mod.HerdrError as exc:
            if exc.code != "ui_busy":
                return "%s: %s" % (exc.code, exc.message)
        except client_mod.HerdrUnavailable as exc:
            return "herdr unreachable: %s" % exc
        time.sleep(delay)
    return error


LOG_NAME = "launch.log"
LOG_LINES = 100


def log_failure(line):
    """Append one line to the plugin's state dir; the last LOG_LINES stay.

    Best effort: a log that cannot be written must not hide the failure it
    was going to record.
    """
    directory = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    if not directory:
        return
    path = os.path.join(directory, LOG_NAME)
    try:
        os.makedirs(directory, exist_ok=True)
        try:
            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except OSError:
            lines = []
        lines = (lines + [line])[-LOG_LINES:]
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    except OSError:
        pass


def report_failure(client, name, error):
    """Say the popup did not open: a notification, and a line in the log.

    The launcher has no terminal (the overlay that started it is gone), so
    these are the only places the user can learn why nothing opened.
    """
    message = "managr: could not open %s (%s)" % (name, error)
    log_failure("%s %s" % (time.strftime("%Y-%m-%dT%H:%M:%S"), message))
    try:
        client.call("notification.show", {"title": message})
    except Exception:  # noqa: BLE001 - the launcher has nowhere else to say it
        pass
    return message


def launch(client, plugin_id, name, cwd, **kwargs):
    """Open the tool's popup, or report why not. Returns True when it opened.

    Everything is caught: an unexpected crash is as invisible as a refusal.
    """
    try:
        error = open_pane(client, plugin_id, name, cwd, **kwargs)
    except Exception as exc:  # noqa: BLE001
        error = "%s: %s" % (exc.__class__.__name__, exc)
    if error:
        report_failure(client, name, error)
        return False
    return True


def decode_argv(text):
    """The custom pane's argv from its JSON, or None when it is not one.

    A non-empty list of strings, nothing else: anything looser would exec
    whatever a malformed value happened to hold.
    """
    try:
        argv = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(argv, list) or not argv or not argv[0]:
        return None
    if not all(isinstance(arg, str) for arg in argv):
        return None
    return argv
