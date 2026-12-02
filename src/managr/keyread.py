"""Reading keys: the raw bytes of a keystroke, decoded into a `Key`.

The overlay puts stdin into raw mode (see `overlay.py`); this is what turns
what a read returns into keys.
"""

import codecs

try:
    import select
except ImportError:  # pragma: no cover - windows
    # mypy types a module name as the module; None marks it missing here.
    select = None  # type: ignore[assignment]


# The escape sequences, as bytes: what a read from the terminal returns.
ESC_BYTES = b"\x1b"
CSI_BYTES = b"\x1b["

# Bytes that are a key of their own rather than text. A UTF-8 multi-byte
# character never starts with one of these, so they can be recognised before
# the character decoder sees them.
CONTROL_KEYS = {
    b"\x03": "ctrl-c",
    b"\x04": "ctrl-d",
    b"\x0d": "enter",
    b"\x0a": "enter",
    b"\x7f": "backspace",
    b"\x08": "backspace",
    b"\t": "tab",
}

# The final byte of a CSI sequence, and the key it stands for.
#
# ECMA-48 lets any byte in 0x40-0x7E end a CSI sequence, but a terminal only
# sends the ones below. Accepting any of them would swallow the character
# typed right after an Escape: ESC "[" "x" would be read as one unknown
# sequence, and the "x" would be lost.
CSI_FINALS = {
    b"A": "up",
    b"B": "down",
    b"C": "right",
    b"D": "left",
    b"H": "home",
    b"F": "end",
    b"Z": "backtab",
}

# The "~" family names its key with the parameter in front of it: ESC[3~ is
# Delete, ESC[5~ is PageUp.
CSI_TILDE = {
    "1": "home",
    "2": "insert",
    "3": "delete",
    "4": "end",
    "5": "pageup",
    "6": "pagedown",
    "7": "home",
    "8": "end",
}

# ctrl+u is not one of the control keys the decoder knows, so it arrives as
# a control character inside a "char" key. The decoding is left alone and
# the key is recognised here, next to the other scroll keys.
CTRL_U = "\x15"

# The scroll keys, and how far each one moves: the sign of the move, and
# whether it is a page or a row. Both the layers and the navigatrs read
# this table, and the mover they hand it to is what differs between them.
#
# `j` and `k` are not among them: they are actions in the panes and the
# navigation layers, and taking them would make those actions unreachable.
SCROLL_KEYS = {
    "up": (-1, False),
    "down": (1, False),
    "pageup": (-1, True),
    "pagedown": (1, True),
    "ctrl-d": (1, True),
    "ctrl-u": (-1, True),
}


class Key:
    """A decoded keystroke."""

    def __init__(self, name, char=""):
        self.name = name        # "char", "esc", "enter", "backspace", "up", ...
        self.char = char


def decode(data):
    """Turn the bytes of one complete key into a Key.

    `KeyReader` is what the overlay actually uses: a read from the terminal
    can hold several keys, or half of one, and this function cannot tell the
    difference. It stays for callers that already hold a whole key.
    """
    if not data:
        return Key("eof")
    name = CONTROL_KEYS.get(data)
    if name is not None:
        return Key(name)
    if data == b"\x1b":
        return Key("esc")
    if data.startswith(CSI_BYTES):
        return decode_sequence(data)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return Key("unknown")
    if len(text) == 1:
        return Key("char", text)
    return Key("unknown")


def decode_sequence(sequence):
    """Decode a complete escape sequence, e.g. b"\\x1b[A"."""
    tail = sequence[2:]
    if not tail:
        return Key("unknown")
    final = tail[-1:]
    name = CSI_FINALS.get(final)
    if name is not None:
        return Key(name)
    if final == b"~":
        # ESC[3~ is Delete: the "~" family names the key with the parameter
        # in front of it.
        return Key(CSI_TILDE.get(tail[:-1].decode("ascii", "replace"), "unknown"))
    return Key("unknown")


def csi_final(data):
    """The index of the byte that ends a CSI sequence, or None.

    The final byte has to be one a terminal actually sends. ECMA-48 allows
    any byte in 0x40-0x7E, but accepting any of them would swallow the
    character typed right after an Escape: ESC "[" "x" would be read as one
    unknown sequence, and the "x" would be lost.
    """
    for index in range(2, len(data)):
        byte = data[index : index + 1]
        if not 0x40 <= byte[0] <= 0x7E:
            # A parameter or intermediate byte: the final byte is still to
            # come.
            continue
        if byte in CSI_FINALS or byte == b"~":
            return index
        # A byte that cannot end a sequence: this is not a CSI sequence at
        # all, so the "[" was a literal "[" the user typed.
        return None
    return None


# A lone ESC is ambiguous: it is either the Escape key or the first byte of
# an escape sequence such as "\x1b[A". Wait this long for the rest of the
# sequence before deciding that it is Escape.
ESC_TIMEOUT = 0.05


class KeyReader:
    """Turn a byte stream into one Key at a time.

    A single read from the terminal can return several keystrokes ("pv"), the
    first half of a multi-byte character, or the beginning of an escape
    sequence. Decoding the whole read as one key loses all of it -- "pv"
    becomes one unknown key and both keystrokes vanish. So the reader keeps a
    pending buffer and hands out one key at a time.
    """

    def __init__(self, fd, escape_timeout=ESC_TIMEOUT):
        self.fd = fd
        self.escape_timeout = escape_timeout
        self._buffer = b""
        # An incremental decoder holds the bytes of a character that arrived
        # split across two reads, so a multi-byte character is not lost.
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._partial = False

    def feed(self, data):
        """Add bytes read from the terminal to the pending buffer."""
        self._buffer += data

    def keys(self):
        """Every key that can be decoded from the buffer right now.

        Stops when the buffer holds only a partial key: the caller should
        read more bytes and feed them.
        """
        while True:
            key = self.next_key()
            if key is None:
                return
            yield key

    def next_key(self):
        """The next key, or None when the buffer holds an incomplete one."""
        if not self._buffer:
            return None
        if self._buffer.startswith(b"\x1b"):
            return self._escape_key()
        return self._utf8_key()

    # -- the two kinds of key ------------------------------------------------

    def _escape_key(self):
        """A key that starts with ESC.

        The escape branch never goes through the UTF-8 decoder: an escape
        sequence is not text. Only a complete sequence is decoded; a partial
        one waits for the rest, and a lone ESC becomes the Escape key once
        we know no more bytes are coming.
        """
        data = self._buffer
        if len(data) == 1:
            if self._more_coming():
                return None
            self._buffer = b""
            self._reset_partial()
            return Key("esc")
        if data.startswith(CSI_BYTES):
            final = csi_final(data)
            if final is not None:
                sequence = data[: final + 1]
                self._buffer = data[final + 1 :]
                self._reset_partial()
                return decode_sequence(sequence)
            # Not a sequence we know. Either the rest is still on its way,
            # or the "[" was a literal "[" the user typed.
            if self._more_coming():
                return None
            # Give the Escape key back and leave the "[" and whatever
            # follows as ordinary keys: consuming them would lose the
            # character the user typed.
            self._buffer = data[1:]
            self._reset_partial()
            return Key("esc")
        # ESC followed by something that is not a CSI: the ESC is Escape and
        # whatever follows is the next key.
        self._buffer = data[1:]
        self._reset_partial()
        return Key("esc")

    def _utf8_key(self):
        """One character, decoded incrementally.

        The incremental decoder keeps the bytes of a character that has not
        arrived in full yet, so a character split across two reads survives.
        """
        while self._buffer:
            byte = self._buffer[:1]
            name = CONTROL_KEYS.get(byte)
            if name is not None:
                self._buffer = self._buffer[1:]
                # A control key interrupts a half-decoded character. The
                # decoder still holds the bytes of it, and the *next*
                # keystroke would decode to garbage and be dropped.
                self._reset_partial()
                return Key(name)
            if byte == ESC_BYTES:
                # An escape sequence part-way through the buffer, behind a
                # half-decoded character. The character is garbage now; drop
                # it and let the escape branch decode the sequence.
                self._reset_partial()
                return self._escape_key()
            try:
                text = self._decoder.decode(byte)
            except UnicodeDecodeError:
                # Not valid UTF-8. Drop that byte only: the bytes after it
                # are still keys.
                self._decoder.reset()
                self._partial = False
                self._buffer = self._buffer[1:]
                return Key("unknown")
            if text:
                self._partial = False
                self._buffer = self._buffer[1:]
                return Key("char", text)
            # The character is incomplete: the decoder holds the bytes it has
            # seen and finishes them when the rest arrives.
            self._partial = True
            self._buffer = self._buffer[1:]
            if not self._buffer:
                return None
        return None

    def _more_coming(self):
        """True when more bytes are already waiting on the terminal."""
        if select is None:
            return False
        try:
            ready, _, _ = select.select([self.fd], [], [], self.escape_timeout)
        except (OSError, ValueError):
            return False
        return bool(ready)

    def _reset_partial(self):
        """Drop a half-decoded character, e.g. when an escape key interrupts."""
        if self._partial:
            self._decoder.reset()
            self._partial = False
