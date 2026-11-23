"""Each bundled TUI in a popup of its own, titled with its own name.

A popup's border title is its manifest pane's `title`, so lazygit, btop and
yazi each have a `[[panes]]` entry. The overlay is itself the popup, and a
second popup is refused with `ui_busy`, so the pane cannot be opened from the
overlay: the overlay closes, and a detached `launch` process opens the pane
once the slot is free. The pane's command runs with the plugin root as its
working directory, so the directory the tool starts in travels in the
environment (`plugin.pane.open` takes `env`), not in `cwd`: a `cwd` that
moved the command's directory would break the relative `bin/managr`.
"""

import os
import subprocess
import sys
import time

from . import client as client_mod

# The tool's name -> its manifest pane id.
PANES = {"lazygit": "tui-lazygit", "btop": "tui-btop", "yazi": "tui-yazi"}

START_DIR_ENV = "MANAGR_START_DIR"

_BIN = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "bin",
    "managr",
)


def pane_for(entry):
    """The manifest pane that runs this entry, or "".

    Only the bundled program unchanged: the pane's command is fixed in the
    manifest, so an entry whose command the user changed would run the wrong
    thing there and takes the in-overlay hand-over instead.
    """
    if entry is None or entry.name not in PANES:
        return ""
    if tuple(entry.command) != (entry.name,):
        return ""
    return PANES[entry.name]


def spawn_launcher(name, cwd):
    """Start the detached process that opens the pane. False when it cannot.

    It outlives the overlay on purpose: the overlay has to be gone first.
    """
    try:
        subprocess.Popen(
            [sys.executable, _BIN, "launch", name, cwd],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        return False
    return True


def open_pane(client, plugin_id, name, cwd, attempts=50, delay=0.1):
    """Open the tool's pane, waiting for the overlay's popup to close.

    `ui_busy` means the overlay is still there; any other error is final.
    Returns "" when the pane opened, else why it did not.
    """
    params = {
        "plugin_id": plugin_id,
        "entrypoint": PANES[name],
        "placement": "popup",
        "focus": True,
        "env": {START_DIR_ENV: cwd},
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
