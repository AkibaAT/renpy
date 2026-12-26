# Copyright 2004-2025 Tom Rothamel <pytom@bishoujo.us>
#
# Permission is hereby granted, free of charge, to any person
# obtaining a copy of this software and associated documentation files
# (the "Software"), to deal in the Software without restriction,
# including without limitation the rights to use, copy, modify, merge,
# publish, distribute, sublicense, and/or sell copies of the Software,
# and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
# NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE
# LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
# OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION
# WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.


"""Reports main thread Python code, using sys.monitoring."""

from __future__ import annotations

import sys
import threading
from types import CodeType, FrameType
from typing import Any, Callable

monitoring = sys.monitoring
events = monitoring.events

TOOL_ID = monitoring.DEBUGGER_ID


class PythonMonitor:
    """Calls functions when lines run or raise in game files."""

    def __init__(
        self,
        is_game_file: Callable[[str], bool],
        on_line: Callable[[FrameType, int], bool],
        on_raise: Callable[[FrameType, BaseException], None],
    ):
        self._is_game_file = is_game_file
        self._on_line = on_line
        self._on_raise = on_raise
        self._thread = threading.get_ident()
        self._active = False

    def watch(self, lines: bool, exceptions: bool) -> None:
        """Choose what to report, from any thread."""
        if not self._active:
            if not (lines or exceptions):
                return

            monitoring.use_tool_id(TOOL_ID, "Ren'Py")
            monitoring.register_callback(TOOL_ID, events.LINE, self._line)
            monitoring.register_callback(TOOL_ID, events.RAISE, self._raise)
            self._active = True

        monitoring.set_events(TOOL_ID, events.LINE * lines | events.RAISE * exceptions)
        monitoring.restart_events()

    def close(self) -> None:
        """Stop reporting."""
        if self._active:
            monitoring.set_events(TOOL_ID, 0)
            monitoring.free_tool_id(TOOL_ID)
            self._active = False

    def _line(self, code: CodeType, line: int) -> Any:
        if not self._is_game_file(code.co_filename):
            return monitoring.DISABLE

        if threading.get_ident() != self._thread:
            return None

        return None if self._on_line(sys._getframe(1), line) else monitoring.DISABLE

    def _raise(self, code: CodeType, offset: int, exception: BaseException) -> None:
        if self._is_game_file(code.co_filename) and threading.get_ident() == self._thread:
            self._on_raise(sys._getframe(1), exception)
