# Copyright 2026 Akiba <dev@akiba.at>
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

import sys
import threading
from types import CodeType

import renpy

monitoring = sys.monitoring
events = monitoring.events

TOOL_ID = monitoring.DEBUGGER_ID


class PythonMonitor:
    """
    Calls functions when lines run or raise in game files.
    """

    def __init__(self, is_game_file, on_line, on_raise):
        self._is_game_file = is_game_file
        self._on_line = on_line
        self._on_raise = on_raise
        self._thread = threading.main_thread().ident
        self._active = False
        self._events = 0
        self._lock = threading.Lock()

    def _release_locked(self) -> None:
        if self._active:
            monitoring.set_events(TOOL_ID, 0)
            monitoring.register_callback(TOOL_ID, events.LINE, None)
            monitoring.register_callback(TOOL_ID, events.RAISE, None)
            monitoring.free_tool_id(TOOL_ID)
            self._active = False
            self._events = 0

    def watch(self, lines: bool, exceptions: bool, restart: bool = True):
        """
        Chooses what to report, from any thread.
        """

        with self._lock:
            if not (lines or exceptions):
                self._release_locked()
                return

            if not self._active:
                try:
                    monitoring.use_tool_id(TOOL_ID, "Ren'Py")
                except ValueError:
                    try:
                        renpy.display.log.write(
                            "[DAP] sys.monitoring.DEBUGGER_ID is already in use; "
                            "Python line/exception breakpoints are disabled."
                        )
                    except (AttributeError, OSError):
                        pass
                    return

                monitoring.register_callback(TOOL_ID, events.LINE, self._line)
                monitoring.register_callback(TOOL_ID, events.RAISE, self._raise)
                self._active = True

            was_lines = bool(self._events & events.LINE)
            new_events = events.LINE * lines | events.RAISE * exceptions
            if new_events != self._events:
                monitoring.set_events(TOOL_ID, new_events)
                self._events = new_events
            if lines and (restart or not was_lines):
                monitoring.restart_events()

    def close(self):
        """
        Stops reporting.
        """

        with self._lock:
            self._release_locked()

    def _line(self, code: CodeType, line: int):
        if not self._is_game_file(code.co_filename):
            return monitoring.DISABLE

        if threading.get_ident() != self._thread:
            return None

        return None if self._on_line(sys._getframe(1), line) else monitoring.DISABLE

    def _raise(self, code: CodeType, offset: int, exception: BaseException):
        if threading.get_ident() == self._thread and self._is_game_file(code.co_filename):
            self._on_raise(sys._getframe(1), exception)
