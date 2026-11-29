"""A small VT terminal: the screen a serial console's bytes paint.

Enough of a DEC VT (xterm, and the terminals consumers render a guest's
serial log with: avt, xterm.js, pyte) for what TerminalDxe writes: UTF-8
text, CR, LF, BS, and the CSI sequences CUP (H), CUF (C), CUB (D), ED (J)
and EL (K); SGR (m), the modes (h, l) and the rest are read and ignored.

The point is the *pending wrap* (DECAWM's last-column flag): a character
written to the last column leaves the cursor there, and the line wraps (at
the bottom row, the screen scrolls) only when the next printable character
comes. A CR, a LF or a cursor move before it clears the flag instead.
``deferred_wrap=False`` wraps at once, as GraphicsConsole does: the
control a check compares with.
"""

from __future__ import annotations

import codecs

_ESC = "\x1b"


class Screen:
    """A cols x lines screen, fed the bytes a terminal would be sent."""

    def __init__(self, cols: int, lines: int, deferred_wrap: bool = True) -> None:
        """An empty screen, its cursor at the top left."""
        self.cols = cols
        self.lines = lines
        self.deferred_wrap = deferred_wrap
        self.cells: list[list[str]] = [[" "] * cols for _ in range(lines)]
        self.row = 0
        self.col = 0
        self.pending = False
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._seq = ""

    def rows(self) -> list[str]:
        """Each row's text, trailing blanks dropped."""
        return ["".join(r).rstrip(" ") for r in self.cells]

    def feed(self, data: bytes) -> None:
        """Paint data; a sequence or character split across feeds is kept."""
        for ch in self._decoder.decode(data):
            if self._seq:
                self._escape(ch)
            elif ch == _ESC:
                self._seq = ch
            elif ch == "\r":
                self.col = 0
                self.pending = False
            elif ch == "\n":
                self._linefeed()
            elif ch == "\b":
                self.pending = False
                self.col = max(self.col - 1, 0)
            elif ch >= " " and ch != "\x7f":
                self._print(ch)

    def _linefeed(self) -> None:
        self.pending = False
        if self.row == self.lines - 1:
            del self.cells[0]
            self.cells.append([" "] * self.cols)
        else:
            self.row += 1

    def _print(self, ch: str) -> None:
        if self.pending:
            self.col = 0
            self._linefeed()
        self.cells[self.row][self.col] = ch
        if self.col < self.cols - 1:
            self.col += 1
        elif self.deferred_wrap:
            self.pending = True
        else:
            self.col = 0
            self._linefeed()

    def _escape(self, ch: str) -> None:
        self._seq += ch
        if len(self._seq) == 2:
            if ch != "[":
                self._seq = ""  # a two-byte escape: nothing TerminalDxe sends
            return
        if not ("@" <= ch <= "~"):
            return
        body = self._seq[2:-1]
        self._seq = ""
        if body.startswith(("?", "=")):
            return  # a mode: the cursor's visibility, the screen mode
        args = [int(x) if x.isdigit() else 0 for x in body.split(";")] if body else []
        first = args[0] if args else 0
        if ch in "Hf":
            row = (args[0] if args and args[0] else 1) - 1
            col = (args[1] if len(args) > 1 and args[1] else 1) - 1
            self.row = min(max(row, 0), self.lines - 1)
            self.col = min(max(col, 0), self.cols - 1)
            self.pending = False
        elif ch == "C":
            self.col = min(self.col + max(first, 1), self.cols - 1)
            self.pending = False
        elif ch == "D":
            self.col = max(self.col - max(first, 1), 0)
            self.pending = False
        elif ch == "J" and first == 2:
            self.cells = [[" "] * self.cols for _ in range(self.lines)]
        elif ch == "K" and first == 0:
            self.cells[self.row][self.col :] = [" "] * (self.cols - self.col)
