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

"""Runs functions on the main thread, from any thread."""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Callable

import renpy


class GameBusy(Exception):
    """Raised when the game doesn't respond in time."""


class Call:
    """A function that waits for the main thread."""

    def __init__(self, function: Callable[[], Any], interacting: bool):
        self.function = function
        self.interacting = interacting
        self.done = threading.Event()
        self.result: Any = None
        self.exception: BaseException | None = None

    def run(self) -> None:
        try:
            self.result = self.function()
        except BaseException as e:
            if is_control_exception(e):
                self.result = True
                raise

            self.exception = e
        finally:
            self.done.set()


calls: deque[Call] = deque()


def is_control_exception(exception: BaseException) -> bool:
    """Tell exceptions that change what the game does from errors."""
    return not isinstance(exception, Exception) or isinstance(
        exception, (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction)
    )


def run_calls(interacting: bool = True) -> None:
    """Run the waiting functions. Main thread only."""
    for call in list(calls):
        if call.interacting and not interacting:
            continue

        try:
            calls.remove(call)
        except ValueError:
            continue

        call.run()


RUN_CALLS = (run_calls, (), {})


def run(function: Callable[[], Any], timeout: float = 5.0, interacting: bool = False) -> Any:
    """Run a function on the main thread, returning its result."""
    if threading.current_thread() is threading.main_thread():
        return function()

    call = Call(function, interacting)
    calls.append(call)
    end = time.monotonic() + timeout

    while not call.done.is_set():
        interface = renpy.display.interface

        if interface is not None and call in calls and RUN_CALLS not in interface.invoke_queue:
            interface.invoke_queue.append(RUN_CALLS)
            interface.post_time_event()

        if call.done.wait(0.02) or time.monotonic() < end:
            continue

        try:
            calls.remove(call)
        except ValueError:
            # The main thread is running it.
            call.done.wait(timeout)

        if not call.done.is_set():
            raise GameBusy("The game is busy")

    if call.exception is not None:
        raise call.exception

    return call.result
